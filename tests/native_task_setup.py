"""Exercise live setup selection, task-scoped settings and paused restoration."""

# ruff: noqa: E402
import json
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(sys.argv[1]).resolve()
ROOT.mkdir(parents=True, exist_ok=True)
source = Path(sys.argv[2]) if len(sys.argv) > 2 else None
os.environ['OTSC_DATA_DIR'] = str(ROOT / 'private-data')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import AppKit as A
import objc

from otsc.app import Controller
from otsc.practice import PracticeDeck, PracticePrompt
from otsc.settings import ModelChoice, load_settings
from otsc.task_setup import TaskSetup, save_setup

setup = (TaskSetup.model_validate_json(source.read_text()) if source else
         TaskSetup(id='design', title='Design setup', goal='Discover the workflow, then design the system.',
                   models={'deep': ModelChoice(provider='codex', model='recorded-model', reasoning='low')},
                   parallel_reasoning=False, combined_deep=True))
save_setup(setup)


class Provider:
    def __init__(self, choice):
        self.choice = choice

    def generate_json(self, *args, **kwargs):
        raise AssertionError('This native configuration check must not call a model')


class Audio:
    def __init__(self, *args):
        self.stop_event = threading.Event()

    def start(self):
        pass

    def stop(self):
        self.stop_event.set()


with objc.autorelease_pool():
    A.NSApplication.sharedApplication()
    ui = Controller.alloc().initWithOptions_(SimpleNamespace(demo=True, design_demo=False,
                                                            smoke_test=str(ROOT), disable_midi=True))
    ui.timer.invalidate()
    ui.options.smoke_test = None
    ui.coordinator.close()
    ui.context_builder.close()
    ui.image_worker.close()
    checks = []
    try:
        ui.settings.configured = True
        ui.settings.capture_screen = ui.settings.microphone = ui.settings.system_audio = False
        ui.settings.local_session_memory = False
        original = ui.settings.model_dump(mode='json')
        ui.demo = False
        ui.composer_open = True
        ui.setup_selector.selectItemWithTitle_(setup.title)
        ui.loadTaskSetup_(None)
        assert not ui.running and ui.audio is None
        assert ui.context.goal == setup.goal.strip()
        assert str(ui.goal.stringValue()) == setup.goal.strip()
        assert ui.task_setup.model_dump() == setup.model_dump()
        assert ui.context.repo_root == ''
        checks.append('Task controls load the exact context and setup without capture or model calls')
        ui.relayout()
        ui.root.displayIfNeeded()
        ui.save_view_image(ROOT/'live-setup-ready.png')
        ui.window.setContentSize_((760, 600))
        ui.relayout()
        ui.root.displayIfNeeded()
        ui.save_view_image(ROOT/'live-setup-minimum.png')

        with patch('otsc.providers.provider_for', side_effect=lambda choice, credentials, **kwargs: Provider(choice)):
            for lane in ('quick', 'deep', 'visual', 'context_builder'):
                provider = ui.get_provider(lane)
                if hasattr(provider, 'providers'):
                    assert provider.providers['preferred'].choice.model == getattr(ui.effective_settings(), lane).model
                    if setup.fast_model:
                        assert provider.providers['fast'].choice.model == setup.fast_model.model
                else:
                    role = 'planner' if lane == 'visual' and ui.effective_settings().combined_deep else ('deep' if lane == 'visual' else lane)
                    assert provider.choice.model == getattr(ui.effective_settings(), role).model
            assert ui.image_worker.choice().model == ui.effective_settings().image.model
        checks.append('All live generation workers and the image renderer use the selected task settings')

        ui.context_preparer = Mock()
        ui.capture_context = Mock()
        with patch('otsc.app.AudioCapture', Audio):
            ui.toggleRunning_(None)
        assert ui.running
        assert ui.context_preparer.start.call_args.args[0].goal == setup.goal.strip()
        ui.pause()
        checks.append('Real Start following transition prepares the selected live context; hardware providers are synthetic')

        effective = ui.effective_settings().model_copy(deep=True)
        effective.deep.model = 'edited-task-model'
        ui.apply_settings(effective)
        assert ui.effective_settings().deep.model == 'edited-task-model'
        assert ui.settings.deep.model == original['deep']['model']
        assert load_settings().deep.model == original['deep']['model']
        document = ui.make_checkpoint()
        ui.newTask_(None)
        assert ui.task_setup is None
        assert ui.effective_settings().deep.model == original['deep']['model']
        ui.restore_session(document)
        assert not ui.running and ui.context.goal == setup.goal.strip()
        assert ui.effective_settings().deep.model == 'edited-task-model'
        assert load_settings().active_task_setup['models']['deep']['model'] == 'edited-task-model'
        checks.append('Model edits remain task-scoped; checkpoints and startup preferences preserve them without changing defaults')

        general = next(s for s in ui.task_setups if s.id == 'general')
        ui.start_task_setup(general)
        assert ui.context.goal == ''
        assert ui.effective_settings().deep.model == original['deep']['model']
        assert setup.goal.strip() not in json.dumps(ui.context.snapshot().prompt_context())
        checks.append('Switching to general removes the prior task context and restores saved default generation choices')

        ui.start_practice(PracticeDeck(id='test', title='Shared setup practice', setup=setup,
                                      prompts=[PracticePrompt(id='q1', text='Describe the customer workflow.')]))
        assert ui.context.goal == setup.goal.strip()
        assert not ui.running and ui.practice.cursor == 0
        assert 'Describe the customer workflow.' not in json.dumps(ui.context.snapshot().prompt_context())
        assert ui.effective_settings().deep.model == setup.apply(ui.settings).deep.model
        checks.append('Practice selects the same setup while keeping future questions out of live context')
        (ROOT/'report.json').write_text(json.dumps({'passed':True,'checks':checks,'model_calls':0,
                                                   'screen_capture_calls':0,'audio_capture_calls':0},indent=2))
        print(json.dumps({'passed':True,'checks':len(checks)}))
    finally:
        ui.shutdown()

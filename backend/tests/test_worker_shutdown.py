import runpy
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.services import schedule_service


class WorkerShutdownTests(unittest.TestCase):
    def setUp(self):
        config = Path(schedule_service.__file__).resolve().parents[2] / 'gunicorn.conf.py'
        self.exit_worker = runpy.run_path(str(config))['worker_exit']

    def test_waits_for_scheduled_and_manual_scans_before_interpreter_exit(self):
        service = schedule_service.ScheduleService.__new__(schedule_service.ScheduleService)
        service._scheduler = Mock(running=True)
        worker = SimpleNamespace(wsgi=SimpleNamespace(schedule_service=service))
        audio, movie, other = Mock(), Mock(), Mock()
        audio.name, movie.name, other.name = 'gaps-audio', 'gaps-movies', 'APScheduler'
        with patch('threading.enumerate', return_value=[audio, movie, other]):
            self.exit_worker(None, worker)
        service._scheduler.shutdown.assert_called_once_with(wait=True)
        audio.join.assert_called_once_with()
        movie.join.assert_called_once_with()
        other.join.assert_not_called()

    def test_failed_boot_does_not_wait_for_itself(self):
        current = SimpleNamespace(name='gaps-test')
        with patch('threading.enumerate', return_value=[current]), patch('threading.current_thread', return_value=current):
            self.exit_worker(None, SimpleNamespace())

    def test_scheduler_failure_still_drains_background_writes(self):
        service, history = Mock(), Mock()
        service.shutdown.side_effect = RuntimeError('scheduler unavailable')
        history.name = 'gaps-history-compression'
        with patch('threading.enumerate', return_value=[history]), self.assertRaises(RuntimeError):
            self.exit_worker(None, SimpleNamespace(wsgi=SimpleNamespace(schedule_service=service)))
        history.join.assert_called_once_with()

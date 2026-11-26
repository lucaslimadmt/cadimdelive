"""Recuperação de uma trava após saída abrupta e proteção do lote ativo."""

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from filelock import FileLock

from src.ui.jobs import CURATE_ACTION, JobRunner
from src.utils.execution_lock import (
    LOCK_NAME, RECORD_NAME, ExecutionOwner, PipelineBusy, inspect_execution, pipeline_execution, process_status,
)
from src.utils.paths import ROOT


class ExecutionLockTest(TestCase):
    def test_next_execution_recovers_real_dead_pid_and_preserves_audio(self) -> None:
        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch).resolve()
            record = directory / RECORD_NAME
            audio = directory / "audio.m4a"
            audio.write_bytes(b"audio para retomar")
            script = (
                "import os, sys\n"
                "from pathlib import Path\n"
                "from src.utils.execution_lock import pipeline_execution\n"
                "with pipeline_execution('Curar selecionados', 'stale', state_dir=Path(sys.argv[1])):\n"
                "    os._exit(0)\n"
            )
            subprocess.run([sys.executable, "-c", script, str(directory)], cwd=ROOT, timeout=20, check=True)
            previous = ExecutionOwner.model_validate_json(record.read_bytes())
            self.assertNotEqual(previous.pid, os.getpid())
            self.assertIs(process_status(previous.pid)[0], False)
            with patch("src.utils.execution_lock.logger.info") as log:
                with pipeline_execution("Editar em 9:16", "next", state_dir=directory) as current:
                    self.assertEqual(current.pid, os.getpid())
                    self.assertGreaterEqual(current.started_at, previous.started_at)
                    self.assertEqual(ExecutionOwner.model_validate_json(record.read_bytes()).run_id, "next")
                self.assertIn(f"PID {previous.pid}", log.call_args.args[0])
                self.assertIn("órfã", log.call_args.args[0])
            self.assertFalse(record.exists())
            self.assertEqual(audio.read_bytes(), b"audio para retomar")

    def test_manual_reset_clears_orphan_record_and_previous_panel_status(self) -> None:
        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch).resolve()
            record = directory / RECORD_NAME
            record.write_text(ExecutionOwner(pid=987654, started_at=datetime.now(UTC)).model_dump_json(),
                              encoding="utf-8")
            with (patch("src.ui.jobs.STATE_DIR", directory),
                  patch("src.utils.execution_lock.process_status", return_value=(False, None))):
                job = JobRunner()
                job.name, job.run_id, job.launch_failed = CURATE_ACTION, "last", True
                self.assertIn("Desbloqueio manual", job.reset_previous())
                self.assertEqual(job.execution(), ("", False, None, None))
            self.assertFalse(record.exists())

    def test_job_logs_are_individual_and_history_is_appended(self) -> None:
        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch).resolve()
            history = directory / "painel_execucao.log"
            history.write_text("log anterior", encoding="utf-8")

            def launched(args, *, stdout, **kwargs):
                from unittest.mock import Mock

                stdout.write(("executou " + args[-1] + "\n").encode())
                return Mock(**{"poll.return_value": 0})

            with (patch("src.ui.jobs.STATE_DIR", directory), patch("src.ui.jobs.LOGS_DIR", directory / "logs"),
                  patch("src.ui.jobs.LOG_FILE", history), patch("src.ui.jobs.subprocess.Popen", side_effect=launched)):
                job = JobRunner()
                job.start(CURATE_ACTION)
                first = job.run_id
                job.start("Editar em 9:16")
                second = job.run_id
            self.assertNotEqual(first, second)
            self.assertIn("--curar-fila", (directory / "logs" / f"{first}.log").read_text(encoding="utf-8"))
            self.assertIn("--renderizar-curados", (directory / "logs" / f"{second}.log").read_text(encoding="utf-8"))
            content = history.read_text(encoding="utf-8")
            self.assertTrue(content.startswith("log anterior"))
            self.assertIn(first, content)
            self.assertIn(second, content)

    def test_active_job_recognized_after_panel_restart_and_cannot_be_reset(self) -> None:
        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch).resolve()
            log_path = directory / "painel_execucao.log"
            log_path.write_text("log do processo ativo", encoding="utf-8")
            with (patch("src.ui.jobs.STATE_DIR", directory), patch("src.ui.jobs.LOG_FILE", log_path),
                  pipeline_execution(CURATE_ACTION, "active", state_dir=directory) as active):
                fresh = JobRunner()
                self.assertEqual(fresh.execution(), (CURATE_ACTION, True, None, "active"))
                with self.assertRaisesRegex(RuntimeError, f"PID {active.pid}"):
                    fresh.reset_previous()
                with self.assertRaises(RuntimeError):
                    fresh.start("Editar em 9:16")
                self.assertEqual(log_path.read_text(encoding="utf-8"), "log do processo ativo")
                self.assertTrue((directory / RECORD_NAME).exists())

    def test_legacy_lock_remains_exclusive_and_windows_creation_prevents_pid_reuse(self) -> None:
        with TemporaryDirectory(dir="temp") as scratch:
            directory = Path(scratch).resolve()
            with FileLock(str(directory / LOCK_NAME)):
                status = inspect_execution(directory, manual=True)
                self.assertTrue(status.busy)
                self.assertIsNone(status.owner)
                with self.assertRaises(PipelineBusy):
                    with pipeline_execution("job", None, state_dir=directory):
                        self.fail("O lote anterior ainda tem a trava.")
            record = directory / RECORD_NAME
            record.write_text(ExecutionOwner(pid=1234, process_created=100, started_at=datetime.now(UTC)).model_dump_json(),
                              encoding="utf-8")
            with patch("src.utils.execution_lock.process_status", return_value=(True, 200)):
                status = inspect_execution(directory)
            self.assertFalse(status.busy)
            self.assertIn("órfã", status.recovered or "")
            self.assertFalse(record.exists())

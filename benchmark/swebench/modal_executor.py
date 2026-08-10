"""ModalSWEBenchExecutor: SWEBenchExecutor backed by a Modal Sandbox.

Same interface as SWEBenchExecutor; only container lifecycle + command
execution differ. run_tests / get_file_content / write_file / list_files are
inherited unchanged (they route through execute_command).

The sandbox executes tool commands ONLY — no secrets are passed into it; all
LLM calls happen in the local orchestrator process.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Dict, Optional, Tuple

from base.engine.logs import logger
from benchmark.swebench.swebench_executor import SWEBenchExecutor

MODAL_APP_NAME = "delm-step-refresh"
_CMD_MARKER = "__ACI_MODAL_CMD_EOF_7Q__"


def _emit_lifecycle(record: dict) -> None:
    try:
        from src.step_refresh import emit
        emit("sandbox_lifecycle", record)
    except Exception:
        pass


class ModalSWEBenchExecutor(SWEBenchExecutor):
    """Runs SWE-bench instance images as Modal Sandboxes."""

    def __init__(self, *args, sandbox_timeout: int = 3600, **kwargs):
        super().__init__(*args, **kwargs)
        self._sandbox = None
        self._sandbox_created_ts: Optional[float] = None
        self._sandbox_timeout = int(sandbox_timeout)

    async def start_container(self):
        import modal

        id_docker_compatible = self.instance.instance_id.replace("__", "_1776_")
        image_name = f"docker.io/swebench/sweb.eval.x86_64.{id_docker_compatible}:latest".lower()
        logger.info(f"[ModalExecutor] Creating sandbox for {self.instance.instance_id}")
        logger.info(f"[ModalExecutor] Image: {image_name}")

        try:
            app = await modal.App.lookup.aio(MODAL_APP_NAME, create_if_missing=True)
            # SWE-bench images carry python via conda at /opt/miniconda3;
            # add_python provisions Modal's own runtime python without
            # touching the image's conda env.
            image = modal.Image.from_registry(image_name, add_python="3.11")
            self._sandbox = await modal.Sandbox.create.aio(
                image=image,
                app=app,
                timeout=self._sandbox_timeout,
                cpu=2.0,
                memory=4096,
            )
            self._sandbox_created_ts = time.time()
            self.container_id = str(self._sandbox.object_id)
            _emit_lifecycle({
                "event": "create",
                "ts": self._sandbox_created_ts,
                "instance_id": self.instance.instance_id,
                "name_suffix": self.name_suffix,
                "sandbox_id": self.container_id,
                "image": image_name,
            })
            logger.info(f"[ModalExecutor] Sandbox started: {self.container_id}")
            await self._setup_repo()
        except Exception as e:
            await self.cleanup()
            raise RuntimeError(f"Failed to start Modal sandbox: {e}") from e

    async def execute_command(
        self,
        command: str,
        timeout: Optional[int] = None,
        workdir: Optional[str] = None,
        idle_timeout: Optional[int] = None,
    ) -> Tuple[str, int]:
        """Execute a command in the sandbox.

        Parity notes vs the docker path: the same conda activation preamble and
        an in-sandbox `timeout --kill-after` wrapper are used. Idle-based
        killing is not implemented; Modal's exec timeout provides the hard cap.
        """
        if self._sandbox is None:
            raise RuntimeError("Sandbox not started")

        exec_timeout = int(timeout if timeout is not None else self.timeout)
        full_command = (
            "source /opt/miniconda3/bin/activate 2>/dev/null\n"
            "conda activate testbed 2>/dev/null\n"
            f"{command}"
        )
        if workdir:
            full_command = f"cd {workdir}\n{full_command}"
        wrapped = (
            f"cat > /tmp/.aci_cmd.sh <<'{_CMD_MARKER}'\n{full_command}\n{_CMD_MARKER}\n"
            f"timeout --kill-after=10 {max(1, exec_timeout)} bash /tmp/.aci_cmd.sh"
        )
        try:
            proc = await self._sandbox.exec.aio(
                "bash", "-c", wrapped,
                timeout=exec_timeout + 30,
            )
            out = await proc.stdout.read.aio()
            err = await proc.stderr.read.aio()
            rc = await proc.wait.aio()
            output = (out or "")
            if err:
                output = output + ("\n" if output and not output.endswith("\n") else "") + err
            if rc == 124 or rc == 137:
                output += f"\n[Command terminated by watchdog: hard cap {exec_timeout}s]"
                return output, -1
            return output, int(rc or 0)
        except Exception as e:
            return f"Error executing command in sandbox: {e}", -1

    def get_container_id(self) -> Optional[str]:
        return self.container_id

    async def cleanup(self):
        if self._sandbox is not None:
            sandbox_id = self.container_id
            created = self._sandbox_created_ts
            try:
                await self._sandbox.terminate.aio()
                logger.info(f"[ModalExecutor] Sandbox terminated: {sandbox_id}")
            except Exception as e:
                logger.warning(f"[ModalExecutor] terminate failed: {e}")
            finally:
                now = time.time()
                _emit_lifecycle({
                    "event": "teardown",
                    "ts": now,
                    "instance_id": self.instance.instance_id,
                    "name_suffix": self.name_suffix,
                    "sandbox_id": sandbox_id,
                    "runtime_seconds": (now - created) if created else None,
                })
                self._sandbox = None
                self.container_id = None
        if self._temp_dir and self._temp_dir.exists():
            import shutil
            try:
                shutil.rmtree(self._temp_dir)
            except Exception:
                pass
            finally:
                self._temp_dir = None

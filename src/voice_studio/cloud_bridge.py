"""Use the current client executable as a thin, cancellable audio subprocess."""
import sys
from pathlib import Path
from .bridge import WorkerBridge
from .domain import app_root


class CloudBridge(WorkerBridge):
    def _configure_process(self, component):
        self.process.setProgram(sys.executable)
        if getattr(sys, 'frozen', False):
            self.process.setArguments(['--cloud-worker'])
        else:
            self.process.setArguments(['-u', str(app_root() / 'launch_cloud.py'), '--cloud-worker'])
        self.process.setWorkingDirectory(str(app_root()))

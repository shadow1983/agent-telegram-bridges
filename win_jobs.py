"""Current-user Task Scheduler jobs for the Windows installer."""

from pathlib import Path
import subprocess
import sys
import time

import pywintypes
from win32com.client import Dispatch
import win32security

import winbridge


TASK_CREATE = 2
TASK_DONT_ADD_PRINCIPAL_ACE = 16
TASK_LOGON_INTERACTIVE_TOKEN = 3
TASK_RUNLEVEL_LUA = 0
TASK_TRIGGER_LOGON = 9
TASK_ACTION_EXEC = 0
TASK_INSTANCES_IGNORE_NEW = 2
TASK_STATE_QUEUED = 2
TASK_STATE_RUNNING = 4
MARKER = "agent-telegram-bridges/native-windows/v1"
SETTINGS = {
    "AllowDemandStart": True,
    "AllowHardTerminate": True,
    "DisallowStartIfOnBatteries": False,
    "ExecutionTimeLimit": "PT0S",
    "MultipleInstances": TASK_INSTANCES_IGNORE_NEW,
    "RestartCount": 3,
    "RestartInterval": "PT1M",
    "RunOnlyIfIdle": False,
    "RunOnlyIfNetworkAvailable": False,
    "StartWhenAvailable": False,
    "StopIfGoingOnBatteries": False,
    "WakeToRun": False,
}


class JobError(OSError):
    """A scheduler failure safe to report to the user."""


def python_flags():
    return ["-B", "-X", "utf8"] if sys.version_info < (3, 15) else ["-B"]


def _error_codes(error):
    codes = {error.hresult & 0xffffffff}
    if error.excepinfo and isinstance(error.excepinfo[5], int):
        codes.add(error.excepinfo[5] & 0xffffffff)
    return codes


class Scheduler:
    def __init__(self):
        self.python = Path(sys.executable).absolute().with_name("pythonw.exe")
        winbridge.verify_path(self.python)
        if not self.python.is_file():
            raise JobError("Use a stable Windows Python installation that includes pythonw.exe.")
        try:
            self.sid = winbridge.user_sid()
            self.service = Dispatch("Schedule.Service")
            self.service.Connect()
            self.folder = self.service.GetFolder("\\")
        except (pywintypes.com_error, pywintypes.error):
            raise JobError("Task Scheduler is unavailable. Run setup in your signed-in Windows session.") from None

    def name(self, label):
        return f"{label}-{self.sid}"

    def action(self, runtime, script, args):
        winbridge.verify_path(runtime / script)
        if any("%" in str(path) or "$(" in str(path) for path in (self.python, runtime)):
            raise JobError("Windows bridge paths cannot contain percent signs or dollar-parenthesis substitutions.")
        return str(self.python), subprocess.list2cmdline([*python_flags(), str(runtime / script), *args]), str(runtime)

    def _is_self(self, account):
        if account == self.sid:
            return True
        if not account:
            return False
        try:
            sid, _, _ = win32security.LookupAccountName(None, account)
            return win32security.ConvertSidToStringSid(sid) == self.sid
        except pywintypes.error:
            return False

    def _matches(self, task, runtime, script, args):
        descriptor = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            task.GetSecurityDescriptor(winbridge.SECURITY_INFO), win32security.SDDL_REVISION_1)
        winbridge.verify_security(descriptor, require_user_owner=True)
        definition = task.Definition
        principal = definition.Principal
        if (definition.RegistrationInfo.Source != MARKER or principal.GroupId or
                principal.LogonType != TASK_LOGON_INTERACTIVE_TOKEN or principal.RunLevel != TASK_RUNLEVEL_LUA or
                not self._is_self(principal.UserId) or definition.Actions.Count != 1 or definition.Triggers.Count != 1):
            return False
        trigger = definition.Triggers.Item(1)
        action = definition.Actions.Item(1)
        if action.Type != TASK_ACTION_EXEC or trigger.Type != TASK_TRIGGER_LOGON:
            return False
        return (self._is_self(trigger.UserId) and bool(trigger.Enabled) and
                not (trigger.StartBoundary or trigger.EndBoundary) and
                all(value in (None, "", "PT0S") for value in
                    (trigger.Delay, trigger.Repetition.Interval, trigger.Repetition.Duration)) and
                (action.Path, action.Arguments, action.WorkingDirectory) == self.action(runtime, script, args) and
                all(getattr(definition.Settings, name) == value for name, value in SETTINGS.items()))

    def get(self, label, runtime, script, args, *, managed):
        try:
            task = self.folder.GetTask(self.name(label))
        except pywintypes.com_error as error:
            if _error_codes(error) & {0x80070002, 0x80070003}:
                return None
            raise JobError(f"Could not inspect Windows task {label}. Existing tasks are protected.") from None
        try:
            if managed and self._matches(task, runtime, script, args):
                return task
        except (OSError, pywintypes.com_error, pywintypes.error):
            pass
        raise JobError(f"Windows task {label} already exists and does not match the managed bridge.")

    def state(self, label, runtime, script, args, *, managed):
        task = self.get(label, runtime, script, args, managed=managed)
        if task is None:
            return None
        try:
            if task.GetInstances(0).Count or task.State == TASK_STATE_RUNNING:
                return "running"
            if task.State == TASK_STATE_QUEUED:
                return "queued"
            return "ready" if task.Enabled else "stopped"
        except pywintypes.com_error:
            raise JobError(f"Could not read the state of Windows task {label}.") from None

    def install(self, label, runtime, script, args):
        if not (runtime / script).is_file():
            raise JobError(f"The runtime script for Windows task {label} is missing.")
        task = self.get(label, runtime, script, args, managed=True)
        try:
            if task is None:
                definition = self.service.NewTask(0)
                definition.RegistrationInfo.Source = MARKER
                definition.RegistrationInfo.Description = f"Native Telegram bridge ({label}) for the current user."
                definition.Principal.UserId = self.sid
                definition.Principal.LogonType = TASK_LOGON_INTERACTIVE_TOKEN
                definition.Principal.RunLevel = TASK_RUNLEVEL_LUA
                for name, value in SETTINGS.items():
                    setattr(definition.Settings, name, value)
                definition.Triggers.Create(TASK_TRIGGER_LOGON).UserId = self.sid
                action = definition.Actions.Create(TASK_ACTION_EXEC)
                action.Path, action.Arguments, action.WorkingDirectory = self.action(runtime, script, args)
                self.folder.RegisterTaskDefinition(
                    self.name(label), definition, TASK_CREATE | TASK_DONT_ADD_PRINCIPAL_ACE,
                    self.sid, None, TASK_LOGON_INTERACTIVE_TOKEN, winbridge.security_sddl())
                task = self.get(label, runtime, script, args, managed=True)
                if task is None:
                    raise JobError(f"Windows task {label} was not found after registration.")
            if not task.Enabled:
                task.Enabled = True
            if task.State not in (TASK_STATE_RUNNING, TASK_STATE_QUEUED) and not task.GetInstances(0).Count:
                task.Run(None)
        except (pywintypes.com_error, pywintypes.error):
            raise JobError(f"Could not enable or start Windows task {label}. Retry install from your signed-in session.") from None

    def stop(self, label, runtime, script, args):
        task = self.get(label, runtime, script, args, managed=True)
        if task is None:
            return
        try:
            task.Enabled = False
            if task.GetInstances(0).Count or task.State in (TASK_STATE_RUNNING, TASK_STATE_QUEUED):
                try:
                    task.Stop(0)
                except pywintypes.com_error as error:
                    if 0x8004130B not in _error_codes(error):  # SCHED_E_TASK_NOT_RUNNING
                        raise
            deadline = time.monotonic() + 5
            while task.GetInstances(0).Count:
                if time.monotonic() >= deadline:
                    raise JobError(f"Windows task {label} did not stop. Retry stop in your signed-in session.")
                time.sleep(0.1)
        except pywintypes.com_error:
            raise JobError(f"Could not disable or stop Windows task {label}.") from None

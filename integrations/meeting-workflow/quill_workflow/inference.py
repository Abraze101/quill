"""New-job inference policy. Nothing here reads recordings or modifies the login."""
import math
import os
from pathlib import Path
import subprocess
import time


MODEL = "gpt-6.3-astra"
FALLBACK_MODEL = "gpt-5.6-luna"
DEFAULT_CLI = "/Applications/Codex.app/Contents/Resources/codex"
ASTRA_CLI = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
PROFILE = "astra-transcript-v1"
PROFILE_KEY = "quill_inference"
# A Library update preserves the user's configured model. Existing jobs with
# a saved profile continue to use it, even across a workflow update.
ENROLL_NEW_JOBS = False


def managed(stage, settings):
    """Only the built-in unpinned Mac adapters. Never reinterpret custom commands."""
    script = {"route": "codex_routing.py", "notes": "codex_notes.py"}.get(stage)
    if not isinstance(settings, dict):
        return False
    argv = settings.get("command")
    if (not script or settings.get("enabled") is not True or settings.get("model")
            or not isinstance(argv, list) or not all(isinstance(x, str) for x in argv)
            or len(argv) < 4 or len(argv) % 2 or argv[0] != "/usr/bin/python3"
            or argv[1] != str(Path(__file__).resolve().with_name(script))):
        return False
    options = dict(zip(argv[2::2], argv[3::2]))
    required = {"--input": "{input}", "--output": "{output}", "--codex": DEFAULT_CLI}
    if stage == "notes":
        required["--skill"] = "{skill}"
        if "--context" in options:
            required["--context"] = "{context}"
    else:
        required["--companies"] = "{companies}"
    return (len(options) * 2 == len(argv) - 2 and set(options) <= set(required) | {"--timeout"}
            and all(options.get(key) == value for key, value in required.items()))


def freeze(stage, settings, previous=None):
    """Called only on a new task or an explicit release. Leave its command intact."""
    settings.pop(PROFILE_KEY, None)
    if not managed(stage, settings):
        return
    if previous is not None:
        # Releasing a held older task must never opt it in retroactively.
        enroll = previous.get(PROFILE_KEY) == PROFILE
    else:
        # No process, network probe, or extra database work on the capture path.
        enroll = ENROLL_NEW_JOBS and os.access(ASTRA_CLI, os.X_OK)
    if enroll:
        settings[PROFILE_KEY] = PROFILE


def saved_profile(settings):
    """Read the frozen profile across installations. Never execute a command on this check alone."""
    return isinstance(settings, dict) and settings.get(PROFILE_KEY) == PROFILE


def enrolled(stage, settings):
    return saved_profile(settings) and managed(stage, settings)


def verified_cli(timeout):
    """Check the additional app bundle only on the worker, before handing it data."""
    if not os.access(ASTRA_CLI, os.X_OK):
        return False
    try:
        result = subprocess.run(
            ["/usr/bin/codesign", "--verify", "--strict",
             '-R=anchor apple generic and identifier "codex" and certificate leaf[subject.OU] = "2DC432GLL2"',
             ASTRA_CLI], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, env={"PATH": os.defpath}, timeout=timeout)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def preferred(call, executable, model, timeout, *, output=None, cancelled=None):
    """One bounded handoff to the original CLI, before any result is committed."""
    from .pipeline import ModelFailure, WorkflowError
    if executable != DEFAULT_CLI or model is not None:
        raise WorkflowError("This preference requires the standard unpinned Codex adapter")
    if not math.isfinite(timeout) or timeout <= 0:
        raise WorkflowError("Codex timeout must be positive")
    deadline = time.monotonic() + timeout

    def remaining():
        if cancelled and cancelled():
            raise WorkflowError("Review cancelled")
        if output is not None and os.path.lexists(output):
            raise WorkflowError("Review output already exists")
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise WorkflowError("Review timed out")
        return budget

    if verified_cli(min(5, remaining() / 10)):
        try:
            return call(ASTRA_CLI, MODEL, remaining() * 0.7)
        except ModelFailure:
            # No new queue attempt or output. The old adapter retains the same
            # login, guardrails and validation within the original time limit.
            pass
    return call(executable, FALLBACK_MODEL, remaining())

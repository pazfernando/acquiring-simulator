"""Run only the two online CI builds. Never replay a test or a completed build."""
from datetime import timezone
from email.utils import parsedate_to_datetime
import math
import os
import re
import select
import signal
import subprocess
import sys
import time


GOALS = {
    "verify": ["-Dtest=!ConsoleHistoryRouteDynamoIntegrationTest,!ConsolePurchaseBrowserIT,!WsNotifierHandlerIT", "verify"],
    "package": ["-DskipTests", "clean", "package"],
}
DELAYS = (10, 30)
BUDGET = 900
LIMIT = 256 * 1024
# Request a single transport attempt under both Resolver property namespaces.
TRANSPORT = ["-Daether.transport.http.retryHandler.count=0", "-Daether.connector.http.retryHandler.count=0"]
RESOLUTION = re.compile(
    r"(?:Failed to execute goal (?:\S+ )?on project [\w.-]+: )?Could not resolve dependencies for project \S+"
    r"|Plugin \S+ or one of its dependencies could not be resolved:"
    r"|dependency: \S+(?: \([a-z]+\))?"
    r"|BUILD FAILURE")
TRANSFER = re.compile(
    r"Could not transfer artifact \S+ from/to central \(https://repo\.maven\.apache\.org/maven2/?\): "
    r"(?:(?:status code|HTTP Status): (?:429|50[234])\b|Connection reset\b|Read timed out\b|Connect timed out\b)")


def retry_delay(data, minimum, goal="verify"):
    """Only retry explicit Central transfer failures, not generic build errors."""
    if len(data) > LIMIT:
        return None
    found = False
    test_phase = False
    delay = minimum
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeError:
        return None
    for line in lines:
        if "retry-after" in line.lower():
            hint = re.search(r"(?i)\bRetry-After(?::| header with (?:seconds|date) value)\s*(.+)$", line)
            if not hint:
                return None
            value = hint[1].strip()
            try:
                if re.fullmatch("[0-9]{1,10}", value):
                    floor = int(value)
                else:
                    date = parsedate_to_datetime(value)
                    if date.tzinfo != timezone.utc:
                        return None
                    floor = math.ceil(date.timestamp() - time.time())
                delay = max(delay, floor)
            except (ValueError, OverflowError, OSError):
                return None
        if re.search(r"--- (?:surefire|failsafe|maven-(?:surefire|failsafe)-plugin):", line):
            if goal != "package" or test_phase:
                return None
            test_phase = True
        if line.strip() in ("[INFO] Tests are skipped.", "[INFO] Tests are skipped"):
            test_phase = False
        if re.search(r"(?i)checksum|compilation (?:failure|error)|tests run:|there are test failures|"
                     r"non-parseable|malformed pom|unauthorized|forbidden|PKIX|cached in the local repository|"
                     r"could not find artifact|build cancelled|invalid pom|failed to execute goal \S*(?:surefire|failsafe)|"
                     r"\[INFO\]\s+Running |BUILD SUCCESS", line):
            return None
        codes = re.findall(r"(?i)(?:status code|HTTP Status):\s*(\d+)", line)
        if any(code not in {"429", "502", "503", "504"} for code in codes):
            return None
        if not line.startswith(("[ERROR]", "[FATAL]")):
            continue
        message = line[7:].strip()
        if "Could not transfer artifact " in message:
            prefix = message.partition("Could not transfer artifact ")[0].strip()
            if prefix and not (RESOLUTION.fullmatch(prefix) or prefix.startswith((
                    "Non-resolvable parent POM", "Non-resolvable import POM",
                    "The following artifacts could not be resolved:"))):
                return None
            if message.count("Could not transfer artifact ") != 1 or not TRANSFER.search(message):
                return None
            found = True
        elif message and not RESOLUTION.fullmatch(message) and not message.startswith((
                "[ERROR] Some problems were encountered while processing the POMs:",
                "The build could not read 1 project", "The project ", "-> [Help ", "[Help ",
                "To see the full stack trace", "Re-run Maven", "For more information about the errors")):
            return None
    return delay if found and not test_phase else None


def invoke(args, deadline):
    # Drain the entire output without retaining an unbounded log or exposing it to Actions.
    data = bytearray()
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                          env=env, start_new_session=True) as child:
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([child.stdout], [], [], remaining)[0]:
                    raise TimeoutError
                chunk = os.read(child.stdout.fileno(), 16384)
                if not chunk:
                    return child.wait(timeout=max(0, deadline - time.monotonic())), data
                data.extend(chunk[:LIMIT + 1 - len(data)])
        except BaseException:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
            raise


def build(goal):
    deadline = time.monotonic() + BUDGET
    for index, minimum in enumerate((*DELAYS, None)):
        if time.monotonic() >= deadline:
            return 1
        # Refresh cached missing releases only after a confirmed transfer failure.
        args = ["mvn", "-B", "-ntp", *TRANSPORT, *(["-U"] if index else []), *GOALS[goal]]
        code, data = invoke(args, deadline)
        if code == 0:
            print("Maven build succeeded")
            return 0
        delay = retry_delay(data, minimum, goal) if code == 1 and minimum else None
        if delay is None or time.monotonic() + delay >= deadline:
            return code if code > 0 else 1
        print(f"Transient Maven transfer failure; retrying in {delay}s", flush=True)
        time.sleep(delay)
    return 1


if __name__ == "__main__":
    try:
        result = build(sys.argv[1])
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt, KeyError, IndexError):
        result = 1
    if result:
        print("::error::Maven build failed; no further retries")
    sys.exit(result)

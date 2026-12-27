#!/usr/bin/env python3
"""Run the real shell steps of the reusable workflows against a fake GitHub."""
import json, os, re, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
WORKFLOWS = os.environ.get("WORKFLOWS", os.path.join(HERE, "..", ".github", "workflows"))
PUBLIC = "HYRMedia-LLC/whats-the-hundo-issues"
IOS = "HYRMedia-LLC/whats-the-hundo"
ANDROID = "HYRMedia-LLC/whats-the-hundo-android"
DIVIDER = "<!-- issue-sync-internal-notes -->"
TO_PRIVATE = "sync-public-issue-to-private.yml"
TO_PUBLIC = "sync-private-issue-state-to-public.yml"


def steps(name):
    """Return [(step name, condition, {env}, script)] of a workflow file."""
    with open(os.path.join(WORKFLOWS, name)) as file:
        lines = file.read().split("\n")
    found, index = [], 0
    while index < len(lines):
        if lines[index].startswith("      - name: "):
            step = {"name": lines[index][14:], "if": "", "env": {}, "run": ""}
            index += 1
            while index < len(lines) and not lines[index].startswith("      - "):
                line = lines[index]
                if line.startswith("        id: "):
                    step["id"] = line[12:]
                if line.startswith("        if: "):
                    step["if"] = line[12:]
                env = re.match(r"          ([A-Z_]+): (.*)$", line)
                if env:
                    step["env"][env[1]] = env[2].strip("'\"")
                if line == "        run: |":
                    script = []
                    index += 1
                    while index < len(lines) and (lines[index].startswith(" " * 10) or not lines[index]):
                        script.append(lines[index][10:])
                        index += 1
                    step["run"] = "\n".join(script)
                    continue
                index += 1
            found.append(step)
        else:
            index += 1
    return found


class GitHub(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "state.json")
        self.save({"clock": 0, "queue": [], "hooks": [], "calls": [], "writes": [], "discord": [],
                   "assignable": ["octocat"], "writable": [PUBLIC, IOS, ANDROID],
                   "private": [IOS, ANDROID],
                   "repos": {PUBLIC: {}, IOS: {}, ANDROID: {}}})

    def tearDown(self):
        self.dir.cleanup()

    def load(self):
        with open(self.path) as file:
            return json.load(file)

    def save(self, state):
        with open(self.path, "w") as file:
            json.dump(state, file)

    def issue(self, repo, number=1):
        return self.load()["repos"][repo][str(number)]

    def change(self, repo, number=1, action="edited", emit=True, **values):
        state = self.load()
        state["clock"] += 10
        now = "2026-01-01T%02d:%02d:%02dZ" % (state["clock"] // 3600, state["clock"] // 60 % 60, state["clock"] % 60)
        issue = state["repos"][repo].setdefault(str(number), {
            "number": number, "title": "T", "body": "B", "state": "open", "state_reason": None,
            "closed_at": None, "created_at": now, "labels": [], "events": []})
        if "labels" in values:
            values["labels"] = [{"name": n} for n in values["labels"]]
        issue.update(values)
        if action in ("closed", "reopened"):
            issue["state"] = "closed" if action == "closed" else "open"
            issue["state_reason"] = values.get("state_reason", "completed" if action == "closed" else "reopened")
            issue["closed_at"] = now if action == "closed" else None
            issue["events"].append({"event": action, "created_at": now})
        event = {"repo": repo, "action": action, "issue": json.loads(json.dumps(issue))}
        if emit:
            state["queue"].append(event)
        self.save(state)
        return event

    def hook(self, before, *changes):
        state = self.load()
        state["hooks"].append({"before": before, "do": list(changes)})
        self.save(state)

    def run_workflow(self, name, event, inputs, secrets=None):
        """Run each step. Return (exit code, output)."""
        issue, repo = event["issue"], event["repo"]
        values = {
            "github.token": f"job-token:{repo}", "github.repository": repo, "github.server_url": "https://github.com",
            "github.repository_owner": repo.split("/")[0], "github.run_id": "1", "github.event.action": event["action"],
            "github.event.issue.number": str(issue["number"]), "github.event.issue.title": issue["title"],
            "github.event.issue.body": issue["body"] or "", "github.event.issue.state": issue["state"],
            "github.event.issue.html_url": f"https://github.com/{repo}/issues/{issue['number']}",
            "github.event.issue.user.login": "reporter",
            "toJSON(github.event.issue.labels.*.name)": json.dumps([l["name"] for l in issue["labels"]]),
        }
        defaults = {"route_label": "", "assignees": "", "discord_username": "", "discord_avatar_url": "", "discord_mention": ""}
        values.update({f"inputs.{k}": v for k, v in {**defaults, **inputs}.items()})
        secrets = {"issue_sync_token": "sync-token", "discord_webhook_url": "https://discord.invalid", **(secrets or {})}
        values.update({f"secrets.{k}": v for k, v in secrets.items()})
        event_path = os.path.join(self.dir.name, "event.json")
        with open(event_path, "w") as file:
            json.dump(event, file)
        code, output = 0, ""
        for step in steps(name):
            wanted = "failure()" in step["if"] and code != 0 or "always()" in step["if"] or (
                code == 0 and "failure()" not in step["if"])
            if not wanted:
                continue
            env = {key: re.sub(r"\$\{\{ (.*?) \}\}", lambda m: values[m[1]], text) for key, text in step["env"].items()}
            script = os.path.join(self.dir.name, "step.sh")
            with open(script, "w") as file:
                file.write(step["run"])
            try:
                done = subprocess.run(
                    ["bash", "-e", script], capture_output=True, text=True,
                    env={"PATH": os.path.join(HERE, "bin") + ":" + os.environ["PATH"], "HOME": self.dir.name,
                         "LANG": "C.UTF-8", "FAKE_STATE": self.path, "RUNNER_TEMP": self.dir.name,
                         "GITHUB_EVENT_PATH": event_path,
                         "GITHUB_STEP_SUMMARY": os.path.join(self.dir.name, "summary"), **env})
                output += done.stdout + done.stderr
                code = code or done.returncode
                values[f"steps.{step.get('id')}.outcome"] = "failure" if done.returncode else "success"
            except OSError as error:
                code, output = code or 1, output + str(error)
        return code, output

    def deliver(self, event):
        """Run the callers of whats-the-hundo-issues and its two private repositories."""
        if event["repo"] == PUBLIC:
            return [self.run_workflow(TO_PRIVATE, event, {"target_repository": target, "route_label": label})
                    for target, label in ((IOS, "iOS"), (ANDROID, "Android"))]
        if event["action"] in ("closed", "reopened") and "<!-- issue-sync-source:" in (event["issue"]["body"] or ""):
            return [self.run_workflow(TO_PUBLIC, event, {"public_repository": PUBLIC})]
        return []

    def drain(self, limit=20):
        """Deliver events until none are left. Return the results."""
        results = []
        for _ in range(limit):
            state = self.load()
            if not state["queue"]:
                return results
            event = state["queue"].pop(0)
            self.save(state)
            results += self.deliver(event)
        self.fail("the two directions never stop answering each other")

    def mirrored(self, *labels):
        """One public issue with a mirror for each label."""
        self.change(PUBLIC, action="opened", labels=list(labels))
        self.drain()

    def assertStates(self, **expected):
        repos = {"public": PUBLIC, "ios": IOS, "android": ANDROID}
        self.assertEqual({k: self.issue(repos[k])["state"] for k in expected}, expected)


class Sync(GitHub):
    def test_basic_round_trip(self):
        self.mirrored("iOS")
        self.assertTrue(self.issue(IOS)["body"].startswith(f"<!-- issue-sync-source: {PUBLIC}#1 -->"))
        self.assertEqual(self.load()["repos"][ANDROID], {})
        self.change(IOS, action="closed")
        self.drain()
        self.assertStates(public="closed", ios="closed")
        self.change(PUBLIC, action="reopened")
        self.drain()
        self.assertStates(public="open", ios="open")

    def test_public_close_closes_both_mirrors(self):
        self.mirrored("iOS", "Android")
        self.change(PUBLIC, action="closed")
        self.drain()
        self.assertStates(public="closed", ios="closed", android="closed")

    def test_closing_one_mirror_keeps_the_other_open(self):
        self.mirrored("iOS", "Android")
        self.change(IOS, action="closed")
        self.drain()
        self.assertStates(public="open", ios="closed", android="open")
        self.change(ANDROID, action="closed")
        self.drain()
        self.assertStates(public="closed", ios="closed", android="closed")

    def test_public_edit_keeps_a_finished_mirror_closed(self):
        self.mirrored("iOS", "Android")
        self.change(IOS, action="closed", emit=False)
        self.change(PUBLIC, body="more detail")
        self.drain()
        self.assertStates(public="open", ios="closed", android="open")

    def test_missing_divider_keeps_notes(self):
        self.mirrored("iOS")
        body = self.issue(IOS)["body"].replace(DIVIDER, "") + "SECRET NOTES"
        self.change(IOS, emit=False, body=body)
        self.change(PUBLIC, body="edited")
        self.drain()
        self.assertIn("SECRET NOTES", self.issue(IOS)["body"])

    def test_rerun_of_an_old_edit_keeps_new_text(self):
        self.mirrored("iOS")
        old = self.change(PUBLIC, body="old text")
        self.change(PUBLIC, body="new text")
        self.drain()
        self.deliver(old)
        self.assertIn("new text", self.issue(IOS)["body"])

    def test_rerun_of_an_old_close_keeps_the_issue_open(self):
        self.mirrored("iOS")
        old = self.change(IOS, action="closed")
        self.drain()
        self.change(IOS, action="reopened")
        self.drain()
        self.deliver(old)
        self.drain()
        self.assertStates(public="open", ios="open")

    def test_mirror_closed_for_both_sides_then_reopened_in_private(self):
        self.mirrored("iOS", "Android")
        self.change(PUBLIC, action="closed")
        self.drain()
        self.change(IOS, action="reopened")
        self.drain()
        self.assertStates(public="open", ios="open")

    def test_reporter_reopen_wins_over_the_echo_of_the_close(self):
        self.mirrored("iOS")
        self.change(PUBLIC, action="closed")
        state = self.load()
        close = state["queue"].pop(0)
        self.save(state)
        self.deliver(close)  # The mirror closes. Its own event waits in the queue.
        self.change(PUBLIC, action="reopened")  # The reporter reopens before that event runs.
        self.drain()
        self.assertStates(public="open", ios="open")

    def test_failed_mirror_alerts_the_owner(self):
        event = self.change(PUBLIC, action="opened", labels=["iOS"])
        code, _ = self.run_workflow(TO_PRIVATE, event, {"target_repository": IOS}, {"issue_sync_token": "expired"})
        self.assertNotEqual(code, 0)
        self.assertEqual(len(self.load()["discord"]), 1)

    def test_reporter_reopen_during_the_close_of_the_mirror_wins(self):
        self.mirrored("iOS")
        self.hook(r"GET .*/whats-the-hundo/issues/1/events", {"repo": PUBLIC, "number": "1", "state": "open"})
        self.change(PUBLIC, action="closed")
        self.drain()
        self.assertStates(public="open", ios="open")

    def test_developer_reopen_during_the_close_of_the_public_issue_wins(self):
        self.mirrored("iOS")
        self.hook(r"PATCH .*/whats-the-hundo-issues/issues/1", {"repo": IOS, "number": "1", "state": "open"})
        self.change(IOS, action="closed")
        self.drain()
        self.assertStates(public="open", ios="open")

    def test_other_mirror_reopen_during_the_close_of_the_public_issue_wins(self):
        self.mirrored("iOS", "Android")
        self.change(ANDROID, action="closed")
        self.drain()
        self.hook(r"PATCH .*/whats-the-hundo-issues/issues/1", {"repo": ANDROID, "number": "1", "state": "open"})
        self.change(IOS, action="closed")
        self.drain()
        self.assertStates(public="open", android="open")

    def test_only_private_issues_of_the_owner_keep_the_public_issue_open(self):
        self.mirrored("iOS")
        body = self.issue(IOS)["body"]
        state = self.load()
        state["repos"]["stranger/fork"] = {}
        state["private"].append("stranger/fork")
        self.save(state)
        self.change("stranger/fork", action="opened", emit=False, body=body)
        self.change(PUBLIC, number=2, action="opened", emit=False, body=body)
        self.change(ANDROID, number=9, action="opened", emit=False, body=body, pull_request={})
        self.change(ANDROID, number=9, emit=False, pull_request={"url": "x"})
        self.change(IOS, action="closed")
        self.drain()
        self.assertStates(public="closed", ios="closed")

    def test_an_old_mirror_with_two_dividers_gets_one(self):
        self.mirrored("iOS")
        self.change(IOS, emit=False, body=self.issue(IOS)["body"] + "one" + DIVIDER + "two")
        self.change(PUBLIC, body="edited")
        self.drain()
        body = self.issue(IOS)["body"]
        self.assertEqual(body.count(DIVIDER), 1)
        self.assertTrue(body.index(DIVIDER) < body.index("one") < body.index("two"))

    def test_notes_that_leave_almost_no_room(self):
        self.mirrored("iOS")
        body = self.issue(IOS)["body"]
        self.change(IOS, emit=False, body=body + "n" * (65536 - len(body) + 1 - 20))
        self.change(PUBLIC, body="y" * 500)
        self.assertEqual([code for code, _ in self.drain()][0], 0)
        self.assertEqual(len(self.issue(IOS)["body"]), 65536)

    def test_close_reason_goes_both_ways(self):
        for reason, expected in (("completed", "completed"), ("not_planned", "not_planned"), ("duplicate", "not_planned")):
            for source, target in ((IOS, PUBLIC), (PUBLIC, IOS)):
                with self.subTest(reason=reason, source=source):
                    self.setUp()
                    self.mirrored("iOS")
                    self.change(source, action="closed", state_reason=reason)
                    self.drain()
                    self.assertEqual(self.issue(target)["state_reason"], expected)

    def test_a_label_event_writes_nothing(self):
        self.mirrored("iOS")
        self.change(PUBLIC, action="labeled", labels=["iOS", "bug"])
        self.drain()
        self.assertEqual([w for w in self.load()["writes"] if w.startswith("PATCH")], [])

    def relabel(self, *labels):
        self.change(PUBLIC, action="labeled", labels=list(labels))
        self.drain()

    def test_a_corrected_label_moves_the_issue(self):
        self.mirrored("iOS")
        self.relabel()
        self.assertStates(public="open", ios="closed")
        self.assertEqual(self.issue(IOS)["state_reason"], "not_planned")
        self.relabel("Android")
        self.assertStates(public="open", ios="closed", android="open")
        self.change(PUBLIC, body="new text")
        self.drain()
        self.assertNotIn("new text", self.issue(IOS)["body"])
        self.change(ANDROID, action="closed")
        self.drain()
        self.assertStates(public="closed", ios="closed", android="closed")

    def test_the_new_label_can_come_before_the_old_one_goes(self):
        self.mirrored("iOS")
        self.relabel("iOS", "Android")
        self.relabel("Android")
        self.assertStates(public="open", ios="closed", android="open")

    def test_a_label_that_comes_back_opens_the_same_mirror_with_its_notes(self):
        self.mirrored("iOS")
        self.change(IOS, emit=False, body=self.issue(IOS)["body"] + "MY NOTES")
        self.relabel()
        self.relabel("iOS")
        self.assertStates(public="open", ios="open")
        self.assertEqual(list(self.load()["repos"][IOS]), ["1"])
        self.assertIn("MY NOTES", self.issue(IOS)["body"])
        self.assertIn("PATCH repos/HYRMedia-LLC/whats-the-hundo/issues/1 body,state", self.load()["writes"])
        self.change(IOS, action="closed")
        self.drain()
        self.assertStates(public="closed", ios="closed")

    def test_a_full_mirror_can_lose_its_label(self):
        self.change(PUBLIC, action="opened", labels=["iOS"], body="x" * 65536)
        self.drain()
        self.assertEqual(len(self.issue(IOS)["body"]), 65536)
        self.relabel()
        self.assertStates(public="open", ios="closed")

    def test_a_label_change_keeps_finished_work_closed(self):
        self.mirrored("iOS", "Android")
        self.change(IOS, action="closed")
        self.drain()
        self.relabel("Android")
        self.relabel("iOS", "Android")
        self.assertStates(public="open", ios="closed", android="open")
        self.assertEqual(self.issue(IOS)["state_reason"], "completed")

    def test_longest_ascii_body_is_mirrored(self):
        self.change(PUBLIC, action="opened", labels=["iOS"], body="x" * 65536)
        self.drain()
        self.assertIn("1", self.load()["repos"][IOS])

    def test_longest_emoji_body_is_mirrored(self):
        self.change(PUBLIC, action="opened", labels=["iOS"], body="\U0001f600" * 65536)
        self.drain()
        self.assertIn("1", self.load()["repos"][IOS])

    def test_long_notes_survive_a_long_public_body(self):
        self.mirrored("iOS")
        self.change(IOS, emit=False, body=self.issue(IOS)["body"] + "n" * 40000 + "END")
        self.change(PUBLIC, body="y" * 60000)
        self.assertEqual([c for c, _ in self.drain()][0], 0)
        self.assertTrue(self.issue(IOS)["body"].rstrip().endswith("n" * 40000 + "END"))

    def test_discord_message_for_the_longest_body(self):
        event = self.change(PUBLIC, action="opened", body="\U0001f600" * 65536)
        code, output = self.run_workflow("issue-opened.yml", event, {})
        self.assertEqual((code, len(self.load()["discord"])), (0, 1), output[-200:])

    def test_a_copy_of_a_mirror_does_not_replace_it(self):
        self.mirrored("iOS")
        self.change(IOS, number=2, action="opened", title="Copy", body=self.issue(IOS)["body"] + "copy notes")
        self.drain()
        self.change(PUBLIC, title="Changed", body="changed")
        self.drain()
        self.assertEqual((self.issue(IOS, 1)["title"], self.issue(IOS, 2)["title"]), ("Changed", "Copy"))
        self.change(IOS, number=2, action="closed")
        self.drain()
        self.assertStates(public="open", ios="open")

    def test_a_mirror_has_one_divider(self):
        nested = DIVIDER[:10] + DIVIDER + DIVIDER[10:]
        self.change(PUBLIC, action="opened", labels=["iOS"], body="before " + nested + " after")
        self.drain()
        self.assertEqual(self.issue(IOS)["body"].count(DIVIDER), 1)
        first = len(self.issue(IOS)["body"])
        for _ in range(3):
            self.change(PUBLIC, action="edited")
            self.drain()
        self.assertEqual(len(self.issue(IOS)["body"]), first)


class NewIssue(GitHub):
    def test_assign_and_notify(self):
        event = self.change(PUBLIC, action="opened")
        code, output = self.run_workflow("issue-opened.yml", event, {"assignees": " octocat ,"})
        self.assertEqual((code, len(self.load()["discord"])), (0, 1), output)
        self.assertNotIn("Assignment failed", json.dumps(self.load()["discord"]))

    def test_a_dropped_assignee_fails_the_job_and_the_message_says_so(self):
        event = self.change(PUBLIC, action="opened")
        code, output = self.run_workflow("issue-opened.yml", event, {"assignees": "OctoCat,renamed-user"})
        self.assertNotEqual(code, 0)
        self.assertIn("did not assign: renamed-user.", output)
        self.assertIn("Assignment failed", json.dumps(self.load()["discord"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)

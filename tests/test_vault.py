import json, os, sys, importlib.util, tempfile, hashlib, subprocess, time
from pathlib import Path

HOOKS = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("vault", HOOKS / "vault.py")
vault = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vault)


def test_emit_event_appends_atomically(tmp_path, monkeypatch):
    journal = tmp_path / ".events.jsonl"
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(journal))
    vault.emit_event({"kind": "commit", "sha": "abc", "slug": "advisy"})
    vault.emit_event({"kind": "artifact", "slug": "advisy", "src": "/x", "dst": "/y", "sha256": "z"})
    lines = journal.read_text().splitlines()
    assert len(lines) == 2
    e1 = json.loads(lines[0])
    assert e1["kind"] == "commit" and e1["sha"] == "abc"
    assert "ts" in e1  # auto-injected ISO-8601 UTC
    assert e1["ts"].endswith("Z")


def test_emit_event_rejects_oversized_line(tmp_path, monkeypatch):
    journal = tmp_path / ".events.jsonl"
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(journal))
    huge = {"kind": "artifact", "msg": "x" * 5000}
    # > PIPE_BUF (4096) — должны truncate'нуть msg, не упасть
    vault.emit_event(huge)
    line = journal.read_text().splitlines()[0]
    assert len(line) < 4096
    rec = json.loads(line)
    assert rec["kind"] == "artifact"
    assert rec.get("_truncated") is True


def test_emit_event_handles_oversized_with_no_truncatable_field(tmp_path, monkeypatch):
    """Record bloat in non-allowlisted fields must still produce valid JSON."""
    journal = tmp_path / ".events.jsonl"
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(journal))
    # No msg/dst/src/stdout/stderr in this rec — truncation loop will no-op.
    # Bloat lives in a nested dict (non-string, non-allowlisted).
    huge = {"kind": "artifact", "slug": "advisy", "payload": {"data": "x" * 5000}}
    vault.emit_event(huge)
    line = journal.read_text().splitlines()[0]
    assert len(line.encode("utf-8")) < 4096
    rec = json.loads(line)  # MUST be valid JSON — this is the bug fix
    assert rec.get("_truncated") is True
    assert rec.get("_reason") == "oversized"
    assert rec["kind"] == "artifact"
    assert "ts" in rec


def test_resolve_slug_longest_prefix(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        "slug: advisy\nrepo_paths:\n  - /Users/x/projects/advisy\n  - /Users/x/projects/advisy-tg\n"
    )
    (vault_root / "projects" / "infra").mkdir(parents=True)
    (vault_root / "projects" / "infra" / "_meta.yml").write_text(
        "slug: infra\nrepo_paths:\n  - /Users/x/projects\n"  # broader prefix
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    projects = vault.load_projects()
    assert set(projects.keys()) == {"advisy", "infra"}
    # advisy-tg cwd → longest prefix wins (advisy beats infra)
    assert vault.resolve_slug("/Users/x/projects/advisy-tg/sub", projects) == "advisy"
    # cwd под infra-only → infra
    assert vault.resolve_slug("/Users/x/projects/other", projects) == "infra"
    # cwd снаружи всех → None
    assert vault.resolve_slug("/tmp/elsewhere", projects) is None


def test_project_init_creates_skeleton(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    rc = vault.cmd_project_init("foo", path="/Users/x/projects/foo")
    assert rc == 0
    pdir = vault_root / "projects" / "foo"
    assert (pdir / "_meta.yml").is_file()
    assert (pdir / "_collect.yml").is_file()
    assert (pdir / "specs").is_dir() and (pdir / "plans").is_dir() and (pdir / "handoffs").is_dir()
    meta = vault._parse_yaml((pdir / "_meta.yml").read_text())
    assert meta["slug"] == "foo"
    assert "/Users/x/projects/foo" in meta["repo_paths"]
    # event записан
    line = (vault_root / ".events.jsonl").read_text().splitlines()[0]
    rec = json.loads(line)
    assert rec["kind"] == "project_init" and rec["slug"] == "foo"


def test_hook_session_start_emits_event_and_outputs_context(tmp_path, monkeypatch, capsys):
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        "slug: advisy\nrepo_paths:\n  - /tmp/repo-advisy\n"
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    os.makedirs("/tmp/repo-advisy", exist_ok=True)
    stdin_payload = json.dumps({"cwd": "/tmp/repo-advisy", "session_id": "sess-123"})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(stdin_payload))
    rc = vault.hook_session_start()
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "advisy" in payload["hookSpecificOutput"]["additionalContext"]
    # event записан
    rec = json.loads((vault_root / ".events.jsonl").read_text().splitlines()[0])
    assert rec["kind"] == "session_start" and rec["slug"] == "advisy" and rec["session_id"] == "sess-123"


def test_hook_session_start_context_includes_absolute_vault_root(tmp_path, monkeypatch, capsys):
    """Баг: инъекция контекста говорила только относительное 'NordVault/timeline/...',
    из-за чего агент угадывал machine-default путь (~/Documents/NordVault) вместо
    реального VAULT_ROOT на конкретной машине. Контекст обязан называть абсолютный путь."""
    vault_root = tmp_path / "SomeVaultDir"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        "slug: advisy\nrepo_paths:\n  - /tmp/repo-advisy-abs\n"
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    os.makedirs("/tmp/repo-advisy-abs", exist_ok=True)
    stdin_payload = json.dumps({"cwd": "/tmp/repo-advisy-abs", "session_id": "sess-abs"})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(stdin_payload))
    rc = vault.hook_session_start()
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    ctx = payload["hookSpecificOutput"]["additionalContext"]
    assert str(vault_root.resolve()) in ctx


def test_hook_session_start_omits_linux_caveat_when_vault_root_is_mac_default(tmp_path, monkeypatch, capsys):
    """Item 8: на машине, где VAULT_ROOT реально РАВЕН $HOME/Documents/NordVault
    (типичный Mac-дефолт), фраза «не угадывай путь — на Linux это не
    ~/Documents/NordVault» вводит в заблуждение — этот путь здесь и есть верный.
    Абсолютный путь при этом остаётся в контексте безусловно."""
    fake_home = tmp_path / "mac-home"
    fake_home.mkdir()
    monkeypatch.setattr(vault, "HOME", fake_home)
    vault_root = fake_home / "Documents" / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        "slug: advisy\nrepo_paths:\n  - /tmp/repo-mac-default\n"
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    os.makedirs("/tmp/repo-mac-default", exist_ok=True)
    stdin_payload = json.dumps({"cwd": "/tmp/repo-mac-default", "session_id": "sess-mac"})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(stdin_payload))
    rc = vault.hook_session_start()
    assert rc == 0
    out = capsys.readouterr().out
    ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert str(vault_root.resolve()) in ctx  # абсолютный путь всегда присутствует
    assert "не угадывай путь" not in ctx.lower()


def test_hook_session_start_includes_linux_caveat_when_vault_root_differs_from_mac_default(tmp_path, monkeypatch, capsys):
    """Item 8 (регресс): когда VAULT_ROOT НЕ совпадает с $HOME/Documents/NordVault
    (типичный Linux-случай), предупреждение обязано остаться."""
    fake_home = tmp_path / "linux-home"
    fake_home.mkdir()
    monkeypatch.setattr(vault, "HOME", fake_home)
    vault_root = fake_home / "NordVault"  # НЕ /Documents/NordVault
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        "slug: advisy\nrepo_paths:\n  - /tmp/repo-linux-default\n"
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    os.makedirs("/tmp/repo-linux-default", exist_ok=True)
    stdin_payload = json.dumps({"cwd": "/tmp/repo-linux-default", "session_id": "sess-linux"})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(stdin_payload))
    rc = vault.hook_session_start()
    assert rc == 0
    out = capsys.readouterr().out
    ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert str(vault_root.resolve()) in ctx
    assert "не угадывай путь" in ctx.lower()


def test_match_globs_relative_to_repo():
    globs = ["docs/superpowers/specs/**/*.md", "docs/superpowers/plans/**/*.md"]
    assert vault.match_globs("/repo", "/repo/docs/superpowers/specs/2026-05-02-x.md", globs) == "docs/superpowers/specs/2026-05-02-x.md"
    assert vault.match_globs("/repo", "/repo/src/main.py", globs) is None
    assert vault.match_globs("/repo", "/other/foo.md", globs) is None


def test_hook_post_tool_use_copies_artifact(tmp_path, monkeypatch):
    # vault setup
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        f"slug: advisy\nrepo_paths:\n  - {tmp_path / 'repo'}\n"
    )
    (vault_root / "projects" / "advisy" / "_collect.yml").write_text(
        'artifact_globs:\n  - "docs/superpowers/specs/**/*.md"\n'
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    # repo file
    repo = tmp_path / "repo" / "docs" / "superpowers" / "specs"
    repo.mkdir(parents=True)
    spec_file = repo / "2026-05-02-feature.md"
    spec_file.write_text("# spec body")
    # hook input
    payload = {
        "session_id": "s1",
        "cwd": str(tmp_path / "repo"),
        "tool_name": "Write",
        "tool_input": {"file_path": str(spec_file)},
    }
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    rc = vault.hook_post_tool_use()
    assert rc == 0
    dst = vault_root / "projects" / "advisy" / "specs" / "2026-05-02-feature.md"
    assert dst.is_file() and dst.read_text() == "# spec body"
    rec = json.loads((vault_root / ".events.jsonl").read_text().splitlines()[0])
    assert rec["kind"] == "artifact" and rec["artifact_kind"] == "spec"
    assert rec["sha256"] == hashlib.sha256(b"# spec body").hexdigest()


def test_hook_post_tool_use_collects_artifact_written_inside_worktree(tmp_path, monkeypatch):
    """Баг: артефакты, написанные внутри git worktree, никогда не собирались.
    _collect_artifact резолвила cwd (worktree) до ГЛАВНОГО репо через _matched_repo_path
    (нужно для верного slug), но потом использовала этот же main-repo путь как БАЗУ для
    match_globs — а fp лежит внутри worktree, не внутри main-repo пути, так что
    match_globs(main_repo, fp, ...) всегда отбраковывал файл. Глоб-матчинг должен идти
    относительно РЕАЛЬНОГО git-toplevel cwd (worktree), а не main-repo."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "projects" / "advisy" / "_collect.yml").write_text(
        'artifact_globs:\n  - "docs/superpowers/specs/**/*.md"\n'
    )
    main_repo = tmp_path / "main-repo"
    main_repo.mkdir()
    for cmd in (["git", "init", "-q"], ["git", "config", "user.email", "t@t"], ["git", "config", "user.name", "t"]):
        subprocess.run(cmd, cwd=main_repo, check=True)
    (main_repo / "README.md").write_text("main\n")
    subprocess.run(["git", "add", "."], cwd=main_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=main_repo, check=True)
    worktree = tmp_path / "worktree-feature"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "feature", str(worktree)],
                    cwd=main_repo, check=True)
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        f"slug: advisy\nrepo_paths:\n  - {main_repo}\n"
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    spec_dir = worktree / "docs" / "superpowers" / "specs"
    spec_dir.mkdir(parents=True)
    spec_file = spec_dir / "2026-09-10-worktree-plan.md"
    spec_file.write_text("# worktree spec body")

    payload = {
        "session_id": "s1",
        "cwd": str(worktree),
        "tool_name": "Write",
        "tool_input": {"file_path": str(spec_file)},
    }
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    rc = vault.hook_post_tool_use()
    assert rc == 0
    dst = vault_root / "projects" / "advisy" / "specs" / "2026-09-10-worktree-plan.md"
    assert dst.is_file() and dst.read_text() == "# worktree spec body"
    rec = json.loads((vault_root / ".events.jsonl").read_text().splitlines()[0])
    assert rec["kind"] == "artifact" and rec["slug"] == "advisy"


def test_git_toplevel_survives_subprocess_timeout(tmp_path, monkeypatch):
    """Item 6: subprocess.TimeoutExpired на git-вызове обязан фолбэчиться так же, как
    любой другой Exception (git недоступен) — не крашить хук."""
    def _raise_timeout(*a, **kw):
        raise subprocess.TimeoutExpired(cmd="git", timeout=5)
    monkeypatch.setattr(subprocess, "check_output", _raise_timeout)
    assert vault._git_toplevel(str(tmp_path)) is None


def test_resolve_worktree_root_survives_subprocess_timeout(tmp_path, monkeypatch):
    def _raise_timeout(*a, **kw):
        raise subprocess.TimeoutExpired(cmd="git", timeout=5)
    monkeypatch.setattr(subprocess, "check_output", _raise_timeout)
    assert vault.resolve_worktree_root(str(tmp_path)) == str(tmp_path)


def test_stop_sweep_survives_subprocess_timeout(tmp_path, monkeypatch):
    """hook_stop sweep не должен падать, если `git log` за окно сессии зависает —
    TimeoutExpired обязан фолбэчиться так же, как обычная ошибка git (continue)."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()  # достаточно для прохождения (Path/".git").exists() чек
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        f"slug: advisy\nrepo_paths:\n  - {repo}\n"
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    def _raise_timeout(*a, **kw):
        raise subprocess.TimeoutExpired(cmd="git", timeout=5)
    monkeypatch.setattr(subprocess, "check_output", _raise_timeout)

    sid = "sess-timeout"
    start_epoch = int(time.time()) - 10
    vault._session_state_path(sid).write_text(
        f"VAULT_SLUG=advisy\nVAULT_SESSION_ID={sid}\nVAULT_START_EPOCH={start_epoch}\nVAULT_CWD={repo}\n"
    )
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    rc = vault.hook_stop()  # must not raise
    assert rc == 0


def test_collect_artifact_falls_back_to_matched_repo_path_when_git_toplevel_fails(tmp_path, monkeypatch):
    """Item 5: когда git-резолв toplevel'а не удаётся (не git-репо), базой для
    glob-матчинга обязан быть _matched_repo_path(meta, cwd) (старое поведение),
    а НЕ сырой cwd — иначе артефакт, лежащий под registered repo_path, но при cwd
    в под-директории без своего .git, отбраковывается."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "projects" / "advisy" / "_collect.yml").write_text(
        'artifact_globs:\n  - "docs/superpowers/specs/**/*.md"\n'
    )
    repo_root = tmp_path / "repo-no-git"
    subdir = repo_root / "subdir"
    subdir.mkdir(parents=True)
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        f"slug: advisy\nrepo_paths:\n  - {repo_root}\n"
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    spec_dir = repo_root / "docs" / "superpowers" / "specs"
    spec_dir.mkdir(parents=True)
    spec_file = spec_dir / "2026-09-10-no-git.md"
    spec_file.write_text("# no-git spec body")

    payload = {
        "session_id": "s1",
        "cwd": str(subdir),  # cwd — под-директория репо, git недоступен (нет .git)
        "tool_name": "Write",
        "tool_input": {"file_path": str(spec_file)},
    }
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    rc = vault.hook_post_tool_use()
    assert rc == 0
    dst = vault_root / "projects" / "advisy" / "specs" / "2026-09-10-no-git.md"
    assert dst.is_file() and dst.read_text() == "# no-git spec body"


def test_collect_commit_writes_event(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "x.txt").write_text("hi")
    subprocess.run(["git", "add", "x.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "first commit"], cwd=repo, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        f"slug: advisy\nrepo_paths:\n  - {repo}\n"
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    payload = {
        "session_id": "s1", "cwd": str(repo), "tool_name": "Bash",
        "tool_input": {"command": "git commit -m 'first commit'"},
        "tool_response": {"stdout": f"[main {sha[:7]}] first commit\n"},
    }
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    rc = vault.hook_post_tool_use()
    assert rc == 0
    lines = (vault_root / ".events.jsonl").read_text().splitlines()
    rec = json.loads(lines[-1])
    assert rec["kind"] == "commit" and rec["sha"] == sha and rec["slug"] == "advisy"


def test_collect_commit_reports_worktree_head_not_main_repo_head(tmp_path, monkeypatch):
    """Item 7: git commit сделан ВНУТРИ git worktree (payload cwd = worktree), но
    _collect_commit раньше делала `git -C <main-repo>` — возвращая HEAD основного
    репо вместо HEAD ветки в worktree. Проверка на РЕАЛЬНОМ `git worktree add`."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    main_repo = tmp_path / "main-repo"
    main_repo.mkdir()
    for cmd in (["git", "init", "-q"], ["git", "config", "user.email", "t@t"], ["git", "config", "user.name", "t"]):
        subprocess.run(cmd, cwd=main_repo, check=True)
    (main_repo / "README.md").write_text("main\n")
    subprocess.run(["git", "add", "."], cwd=main_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "main-init"], cwd=main_repo, check=True)
    main_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=main_repo, text=True).strip()

    worktree = tmp_path / "worktree-feature"
    subprocess.run(["git", "worktree", "add", "-q", "-b", "feature", str(worktree)],
                    cwd=main_repo, check=True)
    (worktree / "feature.txt").write_text("feature work\n")
    subprocess.run(["git", "add", "."], cwd=worktree, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "feature commit"], cwd=worktree, check=True)
    worktree_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=worktree, text=True).strip()
    assert worktree_sha != main_sha  # sanity: worktree HEAD действительно другой коммит

    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        f"slug: advisy\nrepo_paths:\n  - {main_repo}\n"
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    payload = {
        "session_id": "s1", "cwd": str(worktree), "tool_name": "Bash",
        "tool_input": {"command": "git commit -m 'feature commit'"},
        "tool_response": {"stdout": f"[feature {worktree_sha[:7]}] feature commit\n"},
    }
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    rc = vault.hook_post_tool_use()
    assert rc == 0
    lines = (vault_root / ".events.jsonl").read_text().splitlines()
    rec = json.loads(lines[-1])
    assert rec["kind"] == "commit" and rec["sha"] == worktree_sha and rec["slug"] == "advisy"
    assert rec["sha"] != main_sha


def test_collect_commit_skips_non_commit_bash(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        f"slug: advisy\nrepo_paths:\n  - /tmp/repo\n"
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    payload = {"session_id": "s1", "cwd": "/tmp/repo", "tool_name": "Bash",
               "tool_input": {"command": "ls -la"}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    assert not (vault_root / ".events.jsonl").exists() or (vault_root / ".events.jsonl").read_text() == ""


# ---------- item 3: relative tool_input.file_path must be joined with payload cwd ----------

def test_post_tool_use_narrative_event_resolves_relative_file_path_against_cwd(tmp_path, monkeypatch):
    """Item 3: tool_input.file_path может прийти относительным. Раньше realpath(fp)
    резолвился относительно ФАКТИЧЕСКОГО process cwd (os.getcwd() интерпретатора),
    а не payload['cwd'] — narrative-событие не эмитилось, и Stop-хук ложно блокировал
    сессию, реально дописавшую timeline через относительный путь."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    sid = "sess-relfp"
    start_epoch = int(time.time()) - 3600
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "rel1", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})

    # относительный file_path + cwd = сам vault_root => реально указывает на timeline/<today>.md
    payload = {"session_id": sid, "cwd": str(vault_root), "tool_name": "Write",
               "tool_input": {"file_path": f"timeline/{today}.md"}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()

    # проверяем НАПРЯМУЮ по журналу — без mtime-фолбэка, который замаскировал бы баг
    recs = [json.loads(l) for l in (vault_root / ".events.jsonl").read_text().splitlines()]
    narrative_events = [r for r in recs if r.get("kind") == "narrative" and r.get("session_id") == sid]
    assert narrative_events, "относительный file_path должен резолвиться против payload cwd, не process cwd"
    assert narrative_events[0]["day"] == today


# ---------- item 4: robustness — guard/narrative-emission must never crash the hook ----------

def test_post_tool_use_survives_nul_byte_in_file_path(tmp_path, monkeypatch, capsys):
    """NUL-байт в file_path кидает ValueError из os.path.* — ни guard, ни emit
    нарратива не должны ронять hook_post_tool_use."""
    vault_root = tmp_path / "NordVault"
    vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    payload = {"session_id": "s1", "cwd": str(tmp_path), "tool_name": "Write",
               "tool_input": {"file_path": "bad\x00path/timeline/2026-09-10.md"}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    rc = vault.hook_post_tool_use()  # must not raise
    assert rc == 0
    assert capsys.readouterr().out.strip() == ""


# ---------- item 3: PostToolUse guard for vault-narrative paths written outside VAULT_ROOT ----------

def test_post_tool_use_guard_fires_on_narrative_path_outside_vault_root(tmp_path, monkeypatch, capsys):
    """Write to a path that LOOKS like a vault narrative path (…/NordVault/timeline/…),
    directly under (fake) $HOME, but does not resolve under the real VAULT_ROOT — must
    surface a block/reason immediately so the model notices it wrote to the wrong
    machine-default path."""
    fake_home = tmp_path / "wrong-machine-default"
    fake_home.mkdir()
    monkeypatch.setattr(vault, "HOME", fake_home)
    real_vault = tmp_path / "NordVault"
    real_vault.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", real_vault)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(real_vault / ".events.jsonl"))
    wrong_fp = fake_home / "NordVault" / "timeline" / "2026-09-10.md"
    wrong_fp.parent.mkdir(parents=True)
    wrong_fp.write_text("narrative written to the wrong place\n")
    payload = {"session_id": "s1", "cwd": str(tmp_path), "tool_name": "Write",
               "tool_input": {"file_path": str(wrong_fp)}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    out = capsys.readouterr().out
    assert out.strip(), "ожидался decision:block, но post-tool-use ничего не вывел"
    decision = json.loads(out)
    assert decision["decision"] == "block"
    assert str(real_vault.resolve()) in decision["reason"]


def test_post_tool_use_guard_silent_for_write_inside_real_vault_root(tmp_path, monkeypatch, capsys):
    real_vault = tmp_path / "NordVault"
    (real_vault / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", real_vault)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(real_vault / ".events.jsonl"))
    fp = real_vault / "timeline" / "2026-09-10.md"
    fp.write_text("correct narrative\n")
    payload = {"session_id": "s1", "cwd": str(tmp_path), "tool_name": "Write",
               "tool_input": {"file_path": str(fp)}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    out = capsys.readouterr().out
    assert out.strip() == ""


def test_post_tool_use_guard_silent_for_symlinked_path_into_vault_root(tmp_path, monkeypatch, capsys):
    """A NordVault-looking path that resolves INTO the real VAULT_ROOT via a symlink hop
    must be treated as fine — comparison has to be realpath-based, not raw prefix match."""
    real_vault = tmp_path / "RealVault"
    (real_vault / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", real_vault)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(real_vault / ".events.jsonl"))
    link_parent = tmp_path / "somewhere"
    link_parent.mkdir()
    symlink = link_parent / "NordVault"
    symlink.symlink_to(real_vault, target_is_directory=True)
    fp = symlink / "timeline" / "2026-09-10.md"
    payload = {"session_id": "s1", "cwd": str(tmp_path), "tool_name": "Write",
               "tool_input": {"file_path": str(fp)}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    out = capsys.readouterr().out
    assert out.strip() == ""


def test_post_tool_use_guard_silent_for_fixture_like_path(tmp_path, monkeypatch, capsys):
    """Item 2: любой путь с компонентом 'NordVault', за которым позже идёт 'projects'
    (например тестовая фикстура tests/fixtures/NordVault/projects/...), раньше
    ложно триггерил guard. Heuristic обязана требовать, чтобы 'NordVault' сидел
    ПРЯМО под $HOME или $HOME/Documents — фикстурный путь этому не соответствует."""
    real_vault = tmp_path / "NordVault"
    real_vault.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", real_vault)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(real_vault / ".events.jsonl"))
    fp = tmp_path / "tests" / "fixtures" / "NordVault" / "projects" / "advisy" / "x.md"
    fp.parent.mkdir(parents=True)
    fp.write_text("fixture content\n")
    payload = {"session_id": "s1", "cwd": str(tmp_path / "tests"), "tool_name": "Write",
               "tool_input": {"file_path": str(fp)}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    out = capsys.readouterr().out
    assert out.strip() == ""


def test_post_tool_use_guard_fires_on_home_rooted_narrative_guess(tmp_path, monkeypatch, capsys):
    """Item 2 (позитивный кейс): $HOME/NordVault/timeline/... — типичный machine-default
    guess — обязан по-прежнему триггерить guard, когда реальный VAULT_ROOT в другом месте."""
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(vault, "HOME", fake_home)
    real_vault = tmp_path / "ActualVaultRoot"
    real_vault.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", real_vault)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(real_vault / ".events.jsonl"))
    wrong_fp = fake_home / "Documents" / "NordVault" / "timeline" / "2026-09-10.md"
    wrong_fp.parent.mkdir(parents=True)
    wrong_fp.write_text("guessed mac-default path\n")
    payload = {"session_id": "s1", "cwd": str(fake_home), "tool_name": "Write",
               "tool_input": {"file_path": str(wrong_fp)}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    out = capsys.readouterr().out
    assert out.strip(), "ожидался decision:block для $HOME/Documents/NordVault/timeline/..."
    decision = json.loads(out)
    assert decision["decision"] == "block"
    assert str(real_vault.resolve()) in decision["reason"]


def test_post_tool_use_guard_silent_for_symlink_hop_from_home_rooted_guess(tmp_path, monkeypatch, capsys):
    """Item 2 + symlink exemption: путь ВЫГЛЯДИТ как $HOME/NordVault/timeline/... (проходит
    restricted heuristic), но реально это symlink, чей realpath резолвится внутрь
    настоящего VAULT_ROOT — должен остаться silent (realpath-exemption не сломана)."""
    fake_home = tmp_path / "home2"
    fake_home.mkdir()
    monkeypatch.setattr(vault, "HOME", fake_home)
    real_vault = tmp_path / "RealVault"
    (real_vault / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", real_vault)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(real_vault / ".events.jsonl"))
    symlink = fake_home / "NordVault"
    symlink.symlink_to(real_vault, target_is_directory=True)
    fp = symlink / "timeline" / "2026-09-10.md"
    payload = {"session_id": "s1", "cwd": str(fake_home), "tool_name": "Write",
               "tool_input": {"file_path": str(fp)}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    out = capsys.readouterr().out
    assert out.strip() == ""


def test_post_tool_use_guard_silent_for_unrelated_file(tmp_path, monkeypatch, capsys):
    real_vault = tmp_path / "NordVault"
    real_vault.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", real_vault)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(real_vault / ".events.jsonl"))
    fp = tmp_path / "repo" / "docs" / "notes.md"
    fp.parent.mkdir(parents=True)
    fp.write_text("unrelated\n")
    payload = {"session_id": "s1", "cwd": str(tmp_path / "repo"), "tool_name": "Write",
               "tool_input": {"file_path": str(fp)}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    out = capsys.readouterr().out
    assert out.strip() == ""


def test_stop_sweep_picks_up_missed_commits(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    repo = tmp_path / "repo"
    repo.mkdir()
    for cmd in (["git", "init", "-q"], ["git", "config", "user.email", "t@t"], ["git", "config", "user.name", "t"]):
        subprocess.run(cmd, cwd=repo, check=True)
    (repo / "a.txt").write_text("a"); subprocess.run(["git", "add", "."], cwd=repo, check=True)
    start_epoch = int(time.time()) - 1
    subprocess.run(["git", "commit", "-q", "-m", "missed-commit"], cwd=repo, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        f"slug: advisy\nrepo_paths:\n  - {repo}\n"
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    # симулируем session_start state
    sid = "sess-stop-1"
    p = vault._session_state_path(sid)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"VAULT_SLUG=advisy\nVAULT_SESSION_ID={sid}\nVAULT_START_EPOCH={start_epoch}\nVAULT_CWD={repo}\n")
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    rc = vault.hook_stop()
    assert rc == 0
    recs = [json.loads(l) for l in (vault_root / ".events.jsonl").read_text().splitlines()]
    commits = [r for r in recs if r["kind"] == "commit"]
    assert any(r["sha"] == sha and r.get("source") == "stop_sweep" for r in commits)


def test_status_prints_last_events(tmp_path, monkeypatch, capsys):
    vault_root = tmp_path / "NordVault"
    vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "abc"})
    rc = vault.cmd_status()
    assert rc == 0
    captured = capsys.readouterr().out
    assert "advisy" in captured and "abc" in captured


def test_backfill_copies_existing_artifacts(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    repo = tmp_path / "repo"
    spec_dir = repo / "docs" / "superpowers" / "specs"
    spec_dir.mkdir(parents=True)
    (spec_dir / "old-spec.md").write_text("body")
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(
        f"slug: advisy\nrepo_paths:\n  - {repo}\n"
    )
    (vault_root / "projects" / "advisy" / "_collect.yml").write_text(
        'artifact_globs:\n  - "docs/superpowers/specs/**/*.md"\n'
    )
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    rc = vault.cmd_backfill()
    assert rc == 0
    assert (vault_root / "projects" / "advisy" / "specs" / "old-spec.md").read_text() == "body"
    rec = json.loads((vault_root / ".events.jsonl").read_text().splitlines()[0])
    assert rec["kind"] == "artifact" and rec.get("source") == "backfill"


def test_stop_sweep_dedupes_already_logged(tmp_path, monkeypatch):
    # Если SHA уже есть в журнале (post_tool_use), stop_sweep не дублирует.
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    repo = tmp_path / "repo"; repo.mkdir()
    for cmd in (["git", "init", "-q"], ["git", "config", "user.email", "t@t"], ["git", "config", "user.name", "t"]):
        subprocess.run(cmd, cwd=repo, check=True)
    (repo / "a.txt").write_text("a"); subprocess.run(["git", "add", "."], cwd=repo, check=True)
    start_epoch = int(time.time()) - 1
    subprocess.run(["git", "commit", "-q", "-m", "x"], cwd=repo, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(f"slug: advisy\nrepo_paths:\n  - {repo}\n")
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": sha, "session_id": "sess-stop-2", "source": "post_tool_use"})
    sid = "sess-stop-2"
    vault._session_state_path(sid).write_text(f"VAULT_SLUG=advisy\nVAULT_SESSION_ID={sid}\nVAULT_START_EPOCH={start_epoch}\nVAULT_CWD={repo}\n")
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    vault.hook_stop()
    recs = [json.loads(l) for l in (vault_root / ".events.jsonl").read_text().splitlines()]
    commits = [r for r in recs if r["kind"] == "commit" and r["sha"] == sha]
    assert len(commits) == 1  # никакого дубля


# ---------- narrative day-granularity (fix/vault-stop-hook-day-granularity) ----------

def _fake_session_env(monkeypatch, tmp_path, sid, env: dict):
    """Подмена _session_state_path — тесты НЕ должны трогать реальный ~/.claude/hooks/state."""
    state_dir = tmp_path / "hook_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    p = state_dir / f"{sid}.env"
    p.write_text("\n".join(f"{k}={v}" for k, v in env.items()) + "\n")
    monkeypatch.setattr(vault, "_session_state_path", lambda session_id: state_dir / f"{session_id or 'unknown'}.env")


def test_local_day_from_ts_uses_local_timezone(monkeypatch):
    monkeypatch.setenv("TZ", "Etc/GMT+5")  # UTC-5, без DST
    time.tzset()
    try:
        # 02:00 UTC 2026-07-20 → 21:00 местного 2026-07-19 (сутки назад)
        assert vault._local_day_from_ts("2026-07-20T02:00:00Z") == "2026-07-19"
    finally:
        monkeypatch.delenv("TZ", raising=False)
        time.tzset()


def test_local_day_from_ts_falls_back_on_garbage():
    assert vault._local_day_from_ts("garbage") == vault._today_local()
    assert vault._local_day_from_ts(None) == vault._today_local()


def test_stop_hook_blocks_when_only_stale_day_timeline_written(tmp_path, monkeypatch):
    """Кейс 1: коммит сегодня, timeline/<сегодня>.md отсутствует, но timeline/<8 дней назад>.md
    существует и свеж по mtime — старый код (любой timeline/*.md) считал это нарративом.
    Новый код должен требовать нарратив именно за день события → block."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    stale_day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 8 * 86400))
    (vault_root / "timeline" / f"{stale_day}.md").write_text("старая запись\n")  # fresh mtime (just written)

    sid = "sess-day-1"
    start_epoch = int(time.time()) - 8 * 86400
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "abc123", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})  # реальное "сейчас" — TZ-независимо
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    out = buf.getvalue()
    assert out.strip(), "ожидался decision:block, но hook_stop ничего не вывел"
    decision = json.loads(out)
    assert decision["decision"] == "block"


def test_stop_hook_no_block_when_todays_timeline_written(tmp_path, monkeypatch):
    """Кейс 2: та же ситуация, но timeline/<сегодня>.md дописан → нарратив засчитан, block нет."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    stale_day = time.strftime("%Y-%m-%d", time.localtime(time.time() - 8 * 86400))
    (vault_root / "timeline" / f"{stale_day}.md").write_text("старая запись\n")
    (vault_root / "timeline" / f"{today}.md").write_text("сегодняшняя запись\n")  # дописан

    sid = "sess-day-2"
    start_epoch = int(time.time()) - 8 * 86400
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "abc123", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})  # реальное "сейчас" — TZ-независимо
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    out = buf.getvalue()
    assert out.strip() == ""  # никакого decision:block


def test_stop_hook_blocks_on_commitless_ops_day_multiday_session(tmp_path, monkeypatch):
    """Кейс 5 (дефект 3): многодневная сессия, весь loggable за день D-8 (и нарратив за
    D-8 уже записан — check1 молчит), но за СЕГОДНЯ работа шла без коммитов и timeline
    отсутствует → проверка №3 обязана дать отдельный block."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    stale_epoch = time.time() - 8 * 86400
    stale_day = time.strftime("%Y-%m-%d", time.localtime(stale_epoch))  # TZ-независимо: та же epoch, что и в ts
    (vault_root / "timeline" / f"{stale_day}.md").write_text("запись за день D-8\n")  # fresh, покрывает check1
    assert not (vault_root / "timeline" / f"{today}.md").exists()

    sid = "sess-day-5"
    start_epoch = int(stale_epoch)
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "aaa111", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stale_epoch))})
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    out = buf.getvalue()
    assert out.strip(), "ожидался decision:block от проверки №3 (commit-less ops-день)"
    decision = json.loads(out)
    assert decision["decision"] == "block"
    assert today in decision["reason"]


def test_stop_hook_blocks_when_only_log_md_touched(tmp_path, monkeypatch):
    """Кейс 4 (дефект 2): log.md дописан, но timeline/<день>.md нет — log.md больше
    не засчитывается за нарратив, block должен сработать."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    (vault_root / "log.md").write_text(f"## [{today}] ops | что-то\n- строка\n")  # только log.md, timeline нет

    sid = "sess-day-4"
    start_epoch = int(time.time()) - 3600
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "def456", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})  # реальное "сейчас" — TZ-независимо
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    out = buf.getvalue()
    assert out.strip(), "ожидался decision:block (log.md-only не должен засчитываться)"
    decision = json.loads(out)
    assert decision["decision"] == "block"


def test_stop_hook_uses_local_date_not_utc_slice_near_midnight(tmp_path, monkeypatch):
    """Кейс 6: commit ts около полуночи UTC такой, что локальная дата отличается от
    даты в строке ts. TZ фиксируется явно для детерминизма. Обе точки (старт сессии и
    коммит) — один и тот же РЕАЛЬНЫЙ локальный день, чтобы не задеть многодневную
    проверку №3 и изолированно проверить именно конверсию даты в проверке №1.
    Если бы код резал ts[:10] вместо честной UTC→local конверсии, тест упал бы
    (искал timeline не за тот день)."""
    monkeypatch.setenv("TZ", "Etc/GMT+5")  # UTC-5, без DST
    time.tzset()
    try:
        vault_root = tmp_path / "NordVault"
        (vault_root / "projects" / "advisy").mkdir(parents=True)
        (vault_root / "timeline").mkdir(parents=True)
        monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
        monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

        now = time.localtime()  # уже под TZ=Etc/GMT+5
        y, m, d = now.tm_year, now.tm_mon, now.tm_mday
        local_day = time.strftime("%Y-%m-%d", now)
        # коммит в 22:00 местного local_day → 03:00 UTC СЛЕДУЮЩЕГО календарного дня (UTC-5)
        commit_epoch = time.mktime((y, m, d, 22, 0, 0, 0, 0, -1))
        commit_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(commit_epoch))
        assert commit_ts[:10] != local_day  # sanity: naive ts[:10] дал бы другой (следующий) день
        (vault_root / "timeline" / f"{local_day}.md").write_text("запись за локальный день\n")

        # start_epoch — реальный "час назад" (не искусственная TZ-арифметика): важно только,
        # что local-день старта == сегодняшний local-день, а mtime timeline-файла (только что
        # записан) реально свежее этого момента.
        start_epoch = int(time.time()) - 3600
        sid = "sess-day-6"
        vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "ccc789", "session_id": sid, "ts": commit_ts})
        _fake_session_env(monkeypatch, tmp_path, sid,
                           {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                            "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
        import io as _io
        import contextlib
        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            vault.hook_stop()
        out = buf.getvalue()
        assert out.strip() == "", "day должен браться по местному времени, а не срезом ts[:10]"
    finally:
        monkeypatch.delenv("TZ", raising=False)
        time.tzset()


def test_stop_hook_single_day_session_no_block_regression(tmp_path, monkeypatch):
    """Кейс 7: однодневная сессия, началась сегодня, loggable сегодня, timeline/<сегодня>.md
    дописан → НЕ block (регресс на базовый однодневный случай)."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    (vault_root / "timeline" / f"{today}.md").write_text("сегодняшняя запись\n")

    sid = "sess-day-7"
    start_epoch = int(time.time()) - 3600  # сессия началась сегодня
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "ddd000", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})  # реальное "сейчас" — TZ-независимо
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    out = buf.getvalue()
    assert out.strip() == ""


def test_stop_hook_reminder1_text_names_correct_timeline_file(tmp_path, monkeypatch):
    """Б2: текст напоминания №1 обязан ссылаться на timeline/<latest_day>.md — день
    события, а не статический литерал '<сегодня>'. Иначе в целевом кейсе (коммиты
    неделю назад, timeline/<сегодня>.md уже существует) агент допишет не тот файл,
    условие не снимется, блок будет повторяться каждый ход."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    stale_epoch = time.time() - 8 * 86400
    stale_day = time.strftime("%Y-%m-%d", time.localtime(stale_epoch))
    commit_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stale_epoch))
    today = vault._today_local()
    assert stale_day != today
    # timeline/<сегодня>.md уже существует (написан за прошлый повод) — но НЕ за день коммита
    (vault_root / "timeline" / f"{today}.md").write_text("не относится к этому коммиту\n")

    sid = "sess-b2"
    start_epoch = int(stale_epoch) - 3600
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "fff333", "session_id": sid, "ts": commit_ts})
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    out = buf.getvalue()
    assert out.strip()
    decision = json.loads(out)
    assert f"timeline/{stale_day}.md" in decision["reason"]
    assert f"timeline/{today}.md" not in decision["reason"]


def test_stop_hook_check3_message_does_not_promise_no_repeat(tmp_path, monkeypatch):
    """М3: check3 (1b) не должен обещать 'напоминание не повторится' — guard
    stop_hook_active гасит только повтор внутри одной Stop-цепочки; на следующий
    ход того же дня условие не меняется и блок вернётся. Текст обязан явно
    говорить, что повторное завершение не заблокировано, а не что напоминание
    исчезнет."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    stale_epoch = time.time() - 8 * 86400
    stale_day = time.strftime("%Y-%m-%d", time.localtime(stale_epoch))
    commit_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stale_epoch))
    (vault_root / "timeline" / f"{stale_day}.md").write_text("запись за день события\n")  # покрывает check1

    sid = "sess-m3"
    start_epoch = int(stale_epoch)
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "aaa444", "session_id": sid, "ts": commit_ts})
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    out = buf.getvalue()
    assert out.strip()
    decision = json.loads(out)
    assert "не первый день" in decision["reason"]  # check3 действительно сработала
    assert "не блокирует повторное завершение" in decision["reason"]
    assert "напоминание не повторится" not in decision["reason"]


def test_stop_hook_survives_null_ts_in_journal(tmp_path, monkeypatch):
    """М4: .events.jsonl лежит внутри синхронизируемого/руками правящегося vault'а —
    запись с 'ts': null не должна ронять сортировку max() TypeError'ом. Валидная
    запись с настоящим ts должна победить, latest_day должен считаться от неё."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    good_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    (vault_root / "timeline" / f"{today}.md").write_text("сегодняшняя запись\n")

    sid = "sess-m4"
    journal = vault_root / ".events.jsonl"
    lines = [
        json.dumps({"ts": None, "kind": "commit", "slug": "advisy", "sha": "bad000", "session_id": sid}),
        json.dumps({"ts": good_ts, "kind": "commit", "slug": "advisy", "sha": "good111", "session_id": sid}),
    ]
    journal.write_text("\n".join(lines) + "\n")

    start_epoch = int(time.time()) - 3600
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = vault.hook_stop()  # не должен кинуть TypeError на сортировке
    assert rc == 0
    out = buf.getvalue()
    assert out.strip() == ""  # timeline за сегодня уже есть — блока быть не должно


def test_stop_sweep_preserves_actual_commit_date(tmp_path, monkeypatch):
    """М5: git log --format в stop-sweep не тянул дату коммита, emit_event подставлял
    'сейчас'. Коммит, сделанный руками в 23:50, подобранный sweep'ом в 00:05, получал
    завтрашний день. Теперь sweep обязан передавать ts коммита (%ct), а не 'сейчас'."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    repo = tmp_path / "repo"; repo.mkdir()
    for cmd in (["git", "init", "-q"], ["git", "config", "user.email", "t@t"], ["git", "config", "user.name", "t"]):
        subprocess.run(cmd, cwd=repo, check=True)
    (repo / "a.txt").write_text("a")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)

    backdated_epoch = int(time.time()) - 8 * 86400  # коммит "восемь дней назад", не "сейчас"
    env = os.environ.copy()
    env["GIT_AUTHOR_DATE"] = f"{backdated_epoch} +0000"
    env["GIT_COMMITTER_DATE"] = f"{backdated_epoch} +0000"
    subprocess.run(["git", "commit", "-q", "-m", "backdated"], cwd=repo, check=True, env=env)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

    (vault_root / "projects" / "advisy" / "_meta.yml").write_text(f"slug: advisy\nrepo_paths:\n  - {repo}\n")
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    sid = "sess-m5"
    start_epoch = backdated_epoch - 3600
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(repo)})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    vault.hook_stop()

    recs = [json.loads(l) for l in (vault_root / ".events.jsonl").read_text().splitlines()]
    commit_rec = next(r for r in recs if r["kind"] == "commit" and r["sha"] == sha)
    expected_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(backdated_epoch))
    assert commit_rec["ts"] == expected_ts, f"ожидался ts коммита {expected_ts}, получено {commit_rec['ts']}"


def test_stop_hook_no_block_when_session_merely_crosses_midnight(tmp_path, monkeypatch):
    """Б1: сессия 23:50→00:05, вся работа — вчера, timeline за вчера записан.
    Раньше проверка №3 срабатывала на любом start_day != today, включая обычный
    ночной переход через полночь. Теперь требуется реальная длительность > 12ч.
    fake_now/_now_epoch зафиксированы искусственно — тест не зависит от реального
    времени выполнения pytest."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    fake_now = 1_700_000_000.0  # произвольный фиксированный якорь (не реальное "сейчас")
    now_struct = time.localtime(fake_now)
    midnight = time.mktime((now_struct.tm_year, now_struct.tm_mon, now_struct.tm_mday, 0, 0, 0, 0, 0, -1))
    fake_now = midnight + 5 * 60          # 00:05 "сегодня"
    start_epoch = int(midnight - 10 * 60)  # 23:50 "вчера"
    commit_epoch = midnight - 8 * 60       # 23:52 "вчера"

    today_label = time.strftime("%Y-%m-%d", time.localtime(fake_now))
    yesterday_label = time.strftime("%Y-%m-%d", time.localtime(commit_epoch))
    assert yesterday_label != today_label  # sanity: реально пересекли полночь
    commit_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(commit_epoch))

    (vault_root / "timeline" / f"{yesterday_label}.md").write_text("вечерняя работа\n")

    monkeypatch.setattr(vault, "_now_epoch", lambda: int(fake_now), raising=False)
    monkeypatch.setattr(vault, "_today_local", lambda: today_label)

    sid = "sess-midnight"
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "eee222", "session_id": sid, "ts": commit_ts})
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    out = buf.getvalue()
    assert out.strip() == "", "короткая сессия, пересёкшая полночь без работы за 'сегодня', не должна блокироваться"


def test_stop_hook_dedups_when_latest_day_is_today(tmp_path, monkeypatch):
    """М7б: многодневная сессия, коммиты СЕГОДНЯ, timeline/<сегодня>.md отсутствует —
    check1 обязан дать ровно ОДИН ремайндер; check3 не должен дублировать про тот же день
    (дедуп latest_day == today)."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    sid = "sess-dedup"
    start_epoch = int(time.time()) - 8 * 86400  # многодневная сессия
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "ddd555", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})  # коммит сегодня
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    out = buf.getvalue()
    assert out.strip()
    decision = json.loads(out)
    assert "но записи в timeline/log так и нет" in decision["reason"]  # check1 сработал
    assert "не первый день" not in decision["reason"]  # check3 НЕ должен дублировать


def test_stop_hook_both_timelines_missing_gives_two_reminders(tmp_path, monkeypatch):
    """М7в: многодневная сессия, коммиты за день D-8, ОБА timeline (D-8 и сегодня)
    отсутствуют → легитимны ДВА разных напоминания одновременно (check1 + check3)."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    stale_epoch = time.time() - 8 * 86400
    sid = "sess-both-missing"
    start_epoch = int(stale_epoch)
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "eee666", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stale_epoch))})
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    out = buf.getvalue()
    assert out.strip()
    decision = json.loads(out)
    assert "но записи в timeline/log так и нет" in decision["reason"]  # check1
    assert "не первый день" in decision["reason"]  # check3 — оба легитимны


def test_stop_hook_active_guard_suppresses_all_new_checks(tmp_path, monkeypatch):
    """М7г: stop_hook_active=true обязан гасить блок до любых проверок, включая новые
    check1/check3 — регресс на guard не допускается."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    sid = "sess-active-guard"
    start_epoch = int(time.time()) - 8 * 86400  # многодневная, ничего не покрыто — без guard'а точно блокнуло бы
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "fff777", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid, "stop_hook_active": True})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = vault.hook_stop()
    assert rc == 0
    assert buf.getvalue().strip() == ""


def test_local_day_from_ts_more_garbage_shapes():
    """М7д: докстринг обещает устойчивость к любому мусору/отсутствию ts — покрыть
    пустую строку, ISO без 'Z' и календарно невалидную дату, не только 'garbage'/None."""
    assert vault._local_day_from_ts("") == vault._today_local()
    assert vault._local_day_from_ts("2026-07-20T10:00:00") == vault._today_local()  # нет Z
    assert vault._local_day_from_ts("9999-99-99T00:00:00Z") == vault._today_local()  # невалидные месяц/день


def test_stop_hook_never_blocks_without_loggable_events(tmp_path, monkeypatch):
    """Кейс 3: сессия без commit/artifact-событий вообще (многодневная, чисто-исследовательская) —
    НЕ должна блокироваться никогда, даже проверкой №3 (commit-less ops-день)."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    sid = "sess-day-3"
    start_epoch = int(time.time()) - 8 * 86400  # многодневная сессия, но loggable нет
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    out = buf.getvalue()
    assert out.strip() == ""  # никакого decision:block


# ---------- item 1b: Stop-hook block message names the ABSOLUTE timeline path ----------

def test_stop_hook_reminder1_names_absolute_timeline_path_and_offers_no_duplicate_hint(tmp_path, monkeypatch):
    """Item 1b: напоминание №1 обязано называть АБСОЛЮТНЫЙ путь до timeline-файла
    (не относительный `NordVault/timeline/...`) и явно говорить, что если запись уже
    дописана через Bash/другой инструмент — не нужно дублировать секцию."""
    vault_root = tmp_path / "SomeVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    sid = "sess-abs-1"
    start_epoch = int(time.time()) - 3600
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "abs111", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    decision = json.loads(buf.getvalue())
    reason = decision["reason"]
    assert str(vault_root.resolve() / "timeline" / f"{today}.md") in reason
    assert "NordVault/timeline/" not in reason
    assert "не дублируй секцию" in reason


def test_stop_hook_check3_reminder_names_absolute_timeline_path(tmp_path, monkeypatch):
    """Item 1b: напоминание №3 (commit-less ops-день) тоже обязано называть абсолютный
    путь, не `NordVault/timeline/...`."""
    vault_root = tmp_path / "SomeVault2"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    stale_epoch = time.time() - 8 * 86400
    (vault_root / "timeline").mkdir(parents=True)
    stale_day = time.strftime("%Y-%m-%d", time.localtime(stale_epoch))
    (vault_root / "timeline" / f"{stale_day}.md").write_text("запись за день D-8\n")

    sid = "sess-abs-3"
    start_epoch = int(stale_epoch)
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "abs333", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stale_epoch))})
    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    decision = json.loads(buf.getvalue())
    reason = decision["reason"]
    assert str(vault_root.resolve() / "timeline" / f"{today}.md") in reason
    assert "NordVault/timeline/" not in reason


# ---------- item 1a: narrative events for non-Write writers (Bash printf/heredoc/sed, apply_patch) ----------

def test_bash_narrative_event_emitted_for_printf_append(tmp_path, monkeypatch):
    """Item 1a: Bash `printf ... >> $VAULT_ROOT/timeline/<day>.md` должен эмитить
    kind=narrative так же, как Write-путь — контракт явно разрешает append через Bash."""
    vault_root = tmp_path / "NordVault"
    vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    day = "2026-09-10"
    vault_root_abs = os.path.realpath(vault_root)
    payload = {"session_id": "sess-bash-1", "cwd": str(tmp_path), "tool_name": "Bash",
               "tool_input": {"command": f"printf '## entry\\n' >> {vault_root_abs}/timeline/{day}.md"}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    recs = [json.loads(l) for l in (vault_root / ".events.jsonl").read_text().splitlines()]
    narr = [r for r in recs if r.get("kind") == "narrative"]
    assert narr and narr[0]["day"] == day and narr[0]["session_id"] == "sess-bash-1"


def test_bash_narrative_event_emitted_for_heredoc(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"
    vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    day = "2026-09-10"
    cmd = f"cat <<'EOF' >> ~/NordVault/timeline/{day}.md\n## entry\nEOF"
    payload = {"session_id": "sess-bash-2", "cwd": str(tmp_path), "tool_name": "Bash",
               "tool_input": {"command": cmd}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    recs = [json.loads(l) for l in (vault_root / ".events.jsonl").read_text().splitlines()]
    narr = [r for r in recs if r.get("kind") == "narrative"]
    assert narr and narr[0]["day"] == day


def test_bash_narrative_event_emitted_for_sed_i(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"
    vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    day = "2026-09-10"
    payload = {"session_id": "sess-bash-3", "cwd": str(tmp_path), "tool_name": "Bash",
               "tool_input": {"command": f"sed -i 's/foo/bar/' $VAULT_ROOT/timeline/{day}.md"}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    recs = [json.loads(l) for l in (vault_root / ".events.jsonl").read_text().splitlines()]
    narr = [r for r in recs if r.get("kind") == "narrative"]
    assert narr and narr[0]["day"] == day


def test_bash_narrative_event_not_emitted_for_pure_read(tmp_path, monkeypatch):
    """Item 1a: `cat`/`grep`/`head` БЕЗ редиректа в файл — чтение, не нарратив."""
    vault_root = tmp_path / "NordVault"
    vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    day = "2026-09-10"
    vault_root_abs = os.path.realpath(vault_root)
    for cmd in (f"cat {vault_root_abs}/timeline/{day}.md",
                f"grep entry {vault_root_abs}/timeline/{day}.md",
                f"head -5 {vault_root_abs}/timeline/{day}.md"):
        payload = {"session_id": "sess-bash-read", "cwd": str(tmp_path), "tool_name": "Bash",
                   "tool_input": {"command": cmd}}
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
        vault.hook_post_tool_use()
    p = vault_root / ".events.jsonl"
    assert not p.exists() or not any(
        json.loads(l).get("kind") == "narrative" for l in p.read_text().splitlines()
    )


def test_bash_narrative_event_not_emitted_for_unrelated_command(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"
    vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    payload = {"session_id": "sess-bash-unrel", "cwd": str(tmp_path), "tool_name": "Bash",
               "tool_input": {"command": "ls -la && echo hi > /tmp/out.txt"}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    p = vault_root / ".events.jsonl"
    assert not p.exists() or not any(
        json.loads(l).get("kind") == "narrative" for l in p.read_text().splitlines()
    )


def test_apply_patch_style_tool_emits_narrative_event(tmp_path, monkeypatch):
    """Item 1a: инструмент, буквально названный apply_patch (Codex-style агенты), чей
    tool_input содержит абсолютный путь timeline-файла, тоже считается нарративом."""
    vault_root = tmp_path / "NordVault"
    vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    day = "2026-09-10"
    vault_root_abs = os.path.realpath(vault_root)
    patch_text = (f"*** Begin Patch\n*** Update File: {vault_root_abs}/timeline/{day}.md\n"
                  "@@\n+## entry\n*** End Patch\n")
    payload = {"session_id": "sess-apply-1", "cwd": str(tmp_path), "tool_name": "apply_patch",
               "tool_input": {"patch": patch_text}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    recs = [json.loads(l) for l in (vault_root / ".events.jsonl").read_text().splitlines()]
    narr = [r for r in recs if r.get("kind") == "narrative"]
    assert narr and narr[0]["day"] == day and narr[0]["session_id"] == "sess-apply-1"


def test_read_tool_never_counted_as_narrative_write(tmp_path, monkeypatch):
    """Item 1a: Read/Grep/Glob/LS/NotebookRead — явные исключения, даже если их
    tool_input упоминает путь до timeline-файла (чтение — не запись)."""
    vault_root = tmp_path / "NordVault"
    vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    day = "2026-09-10"
    vault_root_abs = os.path.realpath(vault_root)
    for tool in ("Read", "Grep", "Glob", "LS", "NotebookRead"):
        payload = {"session_id": "sess-readonly", "cwd": str(tmp_path), "tool_name": tool,
                   "tool_input": {"file_path": f"{vault_root_abs}/timeline/{day}.md", "pattern": "x"}}
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
        vault.hook_post_tool_use()
    p = vault_root / ".events.jsonl"
    assert not p.exists() or not any(
        json.loads(l).get("kind") == "narrative" for l in p.read_text().splitlines()
    )


def test_bash_narrative_satisfies_stop_hook_for_non_write_session(tmp_path, monkeypatch):
    """End-to-end: сессия дописывает нарратив ТОЛЬКО через Bash (heredoc), без единого
    Write/Edit/MultiEdit — hook_stop не должен блокировать (было бы false-block)."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    sid = "sess-bash-e2e"
    start_epoch = int(time.time()) - 3600
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "bashe2e", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    vault_root_abs = os.path.realpath(vault_root)
    payload = {"session_id": sid, "cwd": str(tmp_path), "tool_name": "Bash",
               "tool_input": {"command": f"printf '## e\\n' >> {vault_root_abs}/timeline/{today}.md"}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()

    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    assert buf.getvalue().strip() == ""


# ---------- item 4: per-session narrative tracking (fix/vault-path-and-worktree-artifacts) ----------

def test_narrative_satisfied_by_own_session_post_tool_use_event(tmp_path, monkeypatch):
    """Сессия сама пишет timeline/<day>.md через Write (PostToolUse эмитит kind=narrative
    событие) → hook_stop за ту же сессию не блокирует."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    sid = "sess-narr-own"
    start_epoch = int(time.time()) - 3600
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "own1", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    # сессия пишет свой нарратив через PostToolUse (Write)
    timeline_fp = vault_root / "timeline" / f"{today}.md"
    payload = {"session_id": sid, "cwd": str(tmp_path), "tool_name": "Write",
               "tool_input": {"file_path": str(timeline_fp)}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    timeline_fp.write_text("своя запись\n")  # сам Write-тул уже положил бы контент; тест дописывает вручную

    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    assert buf.getvalue().strip() == ""


def test_narrative_not_satisfied_by_other_sessions_post_tool_use_event(tmp_path, monkeypatch):
    """Баг, который чиним: сессия B пишет timeline/<day>.md через PostToolUse (обновляя
    mtime файла и оставляя СВОЁ kind=narrative событие). Сессия A (другая, без своего
    события за этот day) не должна засчитывать это за свой нарратив — старая mtime-only
    проверка это пропускала, это и было первопричиной бага."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    sid_a = "sess-narr-a"
    sid_b = "sess-narr-b"
    start_epoch = int(time.time()) - 3600
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "aaa1", "session_id": sid_a,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    # сессия B пишет нарратив через PostToolUse — это её собственное событие, НЕ сессии A
    timeline_fp = vault_root / "timeline" / f"{today}.md"
    payload = {"session_id": sid_b, "cwd": str(tmp_path), "tool_name": "Write",
               "tool_input": {"file_path": str(timeline_fp)}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    timeline_fp.write_text("запись чужой сессии B\n")

    _fake_session_env(monkeypatch, tmp_path, sid_a,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid_a,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid_a})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    out = buf.getvalue()
    assert out.strip(), "ожидался decision:block — чужая сессия не должна засчитываться за нарратив"
    assert json.loads(out)["decision"] == "block"


def test_narrative_mtime_fallback_for_bash_written_timeline_no_hook_event(tmp_path, monkeypatch):
    """Backward-compat: timeline/<day>.md дописан мимо PostToolUse (Bash `printf >>`,
    non-Claude агент) — в журнале НЕТ ни одного kind=narrative события за этот day вообще,
    поэтому проверка обязана упасть на старый mtime-fallback и засчитать нарратив."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    (vault_root / "timeline").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    sid = "sess-narr-bash"
    start_epoch = int(time.time()) - 3600
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "bash1", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    # запись появилась в файловой системе, но НЕ через hook_post_tool_use — событий нет
    (vault_root / "timeline" / f"{today}.md").write_text("printf'ом сбоку\n")

    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    assert buf.getvalue().strip() == ""


# ---------- round-2 review: item 1 — write-command must be TIED to the timeline path ----------

def _narrative_recs(vault_root):
    p = vault_root / ".events.jsonl"
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def _run_bash_post_tool_use(monkeypatch, vault_root, cmd, sid="sess-r2", cwd=None):
    payload = {"session_id": sid, "cwd": cwd or str(vault_root), "tool_name": "Bash",
               "tool_input": {"command": cmd}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()


def test_bash_no_credit_for_stderr_redirect_unrelated_to_path(tmp_path, monkeypatch):
    """`2>/dev/null` is a stderr redirect to /dev/null — the timeline path is only cat's
    read argument, not the redirect target. Must NOT be credited."""
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    abs_root = os.path.realpath(vault_root)
    day = "2026-09-10"
    _run_bash_post_tool_use(monkeypatch, vault_root, f"cat {abs_root}/timeline/{day}.md 2>/dev/null")
    assert not any(r.get("kind") == "narrative" for r in _narrative_recs(vault_root))


def test_bash_no_credit_for_stderr_merge_pipe(tmp_path, monkeypatch):
    """`2>&1 | head` merges stderr into stdout then pipes — no real write to the path."""
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    day = "2026-09-10"
    _run_bash_post_tool_use(monkeypatch, vault_root, f"tail -5 ~/NordVault/timeline/{day}.md 2>&1 | head")
    assert not any(r.get("kind") == "narrative" for r in _narrative_recs(vault_root))


def test_bash_no_credit_when_redirect_target_is_a_different_file(tmp_path, monkeypatch):
    """`grep foo TIMELINE > /tmp/x` — the redirect target is /tmp/x, TIMELINE is just
    grep's read argument. Must NOT be credited."""
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    abs_root = os.path.realpath(vault_root)
    day = "2026-09-10"
    _run_bash_post_tool_use(monkeypatch, vault_root, f"grep foo {abs_root}/timeline/{day}.md > /tmp/x")
    assert not any(r.get("kind") == "narrative" for r in _narrative_recs(vault_root))


def test_bash_no_credit_when_append_target_is_a_different_file(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    abs_root = os.path.realpath(vault_root)
    day = "2026-09-10"
    _run_bash_post_tool_use(monkeypatch, vault_root, f"ls {abs_root}/timeline/{day}.md && echo x >> /tmp/y")
    assert not any(r.get("kind") == "narrative" for r in _narrative_recs(vault_root))


def test_bash_no_credit_for_path_mentioned_in_commit_message(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    day = "2026-09-10"
    _run_bash_post_tool_use(monkeypatch, vault_root,
                             f"git commit -m 'see ~/NordVault/timeline/{day}.md' 2>&1")
    assert not any(r.get("kind") == "narrative" for r in _narrative_recs(vault_root))


def test_bash_narrative_credit_for_tee_a(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    day = "2026-09-10"
    _run_bash_post_tool_use(monkeypatch, vault_root, f"printf 'x' | tee -a ~/NordVault/timeline/{day}.md")
    narr = [r for r in _narrative_recs(vault_root) if r.get("kind") == "narrative"]
    assert narr and narr[0]["day"] == day


def test_bash_narrative_credit_for_python_open_append(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    abs_root = os.path.realpath(vault_root)
    day = "2026-09-10"
    cmd = f"python3 -c \"open('{abs_root}/timeline/{day}.md', 'a').write('x')\""
    _run_bash_post_tool_use(monkeypatch, vault_root, cmd)
    narr = [r for r in _narrative_recs(vault_root) if r.get("kind") == "narrative"]
    assert narr and narr[0]["day"] == day


# ---------- round-2 review: item 4 — path prefix must be anchored, not "NordVault anywhere" ----------

def test_bash_no_credit_for_unrelated_path_that_merely_contains_timeline_component(tmp_path, monkeypatch):
    """`~/projects/infra/docs/timeline/...` — under $HOME and has a 'timeline' component,
    but is NOT under NordVault at all. Must NOT be credited."""
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    _run_bash_post_tool_use(monkeypatch, vault_root, "echo x >> ~/projects/infra/docs/timeline/2026-09-10.md")
    assert not any(r.get("kind") == "narrative" for r in _narrative_recs(vault_root))


# ---------- round-2 review: item 5 — day comes from the WRITE target, not a read source ----------

def test_bash_narrative_day_comes_from_write_target_not_read_source(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    abs_root = os.path.realpath(vault_root)
    read_day = "2026-09-08"
    write_day = "2026-09-09"
    cmd = f"cat {abs_root}/timeline/{read_day}.md >> {abs_root}/timeline/{write_day}.md"
    _run_bash_post_tool_use(monkeypatch, vault_root, cmd)
    narr = [r for r in _narrative_recs(vault_root) if r.get("kind") == "narrative"]
    assert narr and narr[0]["day"] == write_day


# ---------- round-2 review: item 2 — explicit allowlist instead of generic substring search ----------

def test_agent_tool_mentioning_path_gets_no_narrative_credit(tmp_path, monkeypatch):
    """Agent tool_input.prompt TEXT mentions the timeline path — that's not a write."""
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    abs_root = os.path.realpath(vault_root)
    day = "2026-09-10"
    payload = {"session_id": "s1", "cwd": str(tmp_path), "tool_name": "Agent",
               "tool_input": {"prompt": f"please review {abs_root}/timeline/{day}.md and summarize it"}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    assert not any(r.get("kind") == "narrative" for r in _narrative_recs(vault_root))


def test_todowrite_tool_mentioning_path_gets_no_narrative_credit(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    abs_root = os.path.realpath(vault_root)
    day = "2026-09-10"
    payload = {"session_id": "s1", "cwd": str(tmp_path), "tool_name": "TodoWrite",
               "tool_input": {"todos": [{"content": f"update {abs_root}/timeline/{day}.md",
                                          "status": "pending"}]}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    assert not any(r.get("kind") == "narrative" for r in _narrative_recs(vault_root))


def test_apply_patch_add_file_header_emits_narrative_event(tmp_path, monkeypatch):
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    abs_root = os.path.realpath(vault_root)
    day = "2026-09-10"
    patch_text = (f"*** Begin Patch\n*** Add File: {abs_root}/timeline/{day}.md\n"
                  "+## entry\n*** End Patch\n")
    payload = {"session_id": "sess-apply-2", "cwd": str(tmp_path), "tool_name": "apply_patch",
               "tool_input": {"patch": patch_text}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    narr = [r for r in _narrative_recs(vault_root) if r.get("kind") == "narrative"]
    assert narr and narr[0]["day"] == day


def test_notebook_edit_tool_with_matching_notebook_path_emits_narrative_event(tmp_path, monkeypatch):
    """Item 2: NotebookEdit is an explicit allowlist member — checked via its
    `notebook_path` field (the field Claude Code's NotebookEdit tool_input uses)."""
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    abs_root = os.path.realpath(vault_root)
    day = "2026-09-10"
    payload = {"session_id": "sess-nbedit", "cwd": str(tmp_path), "tool_name": "NotebookEdit",
               "tool_input": {"notebook_path": f"{abs_root}/timeline/{day}.md",
                               "new_source": "## entry"}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    vault.hook_post_tool_use()
    narr = [r for r in _narrative_recs(vault_root) if r.get("kind") == "narrative"]
    assert narr and narr[0]["day"] == day


# ---------- round-2 review: item 3 — variable/command-substitution day, relative paths ----------

def test_bash_narrative_credit_for_command_substitution_day(tmp_path, monkeypatch):
    """Item 3a: an unresolvable ($()) day component → credit the CURRENT local day."""
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    today = vault._today_local()
    _run_bash_post_tool_use(monkeypatch, vault_root,
                             "printf 'text' >> ~/NordVault/timeline/$(date +%F).md")
    narr = [r for r in _narrative_recs(vault_root) if r.get("kind") == "narrative"]
    assert narr and narr[0]["day"] == today


def test_bash_narrative_credit_for_vault_var_prefix_with_variable_day(tmp_path, monkeypatch):
    """Item 3c: $VAULT is a recognized vault-root-variable prefix; combined with an
    unresolvable day variable ($D) → still credit today's local day."""
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    today = vault._today_local()
    _run_bash_post_tool_use(monkeypatch, vault_root, "cat >> \"$VAULT/timeline/$D.md\" <<'EOF'")
    narr = [r for r in _narrative_recs(vault_root) if r.get("kind") == "narrative"]
    assert narr and narr[0]["day"] == today


def test_bash_no_credit_for_vault_like_variable_in_day_slot(tmp_path, monkeypatch):
    """Item 3c: a $-prefixed variable in the DAY slot that itself looks like a vault-root
    variable name (starts with VAULT) is ambiguous/suspect — do NOT credit."""
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    _run_bash_post_tool_use(monkeypatch, vault_root,
                             "printf 'x' >> ~/NordVault/timeline/$VAULT_ROOT_something.md")
    assert not any(r.get("kind") == "narrative" for r in _narrative_recs(vault_root))


def test_bash_narrative_credit_for_relative_path_after_cd_into_vault(tmp_path, monkeypatch):
    """Item 3b: bare "timeline/D.md" (no NordVault prefix in the path text itself) is
    credited when the command contains an earlier "cd <vault-path>"."""
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    day = "2026-09-10"
    _run_bash_post_tool_use(monkeypatch, vault_root,
                             f"cd ~/NordVault && cat >> timeline/{day}.md <<EOF",
                             cwd=str(tmp_path))  # payload cwd deliberately OUTSIDE vault_root
    narr = [r for r in _narrative_recs(vault_root) if r.get("kind") == "narrative"]
    assert narr and narr[0]["day"] == day


def test_bash_narrative_credit_for_relative_path_when_cwd_inside_vault_root(tmp_path, monkeypatch):
    """Item 3b: bare "timeline/D.md" is also credited when payload cwd itself resolves
    inside the real VAULT_ROOT, even without an explicit "cd" in the command text."""
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    day = "2026-09-10"
    _run_bash_post_tool_use(monkeypatch, vault_root, f"printf 'x' >> timeline/{day}.md",
                             cwd=str(vault_root))
    narr = [r for r in _narrative_recs(vault_root) if r.get("kind") == "narrative"]
    assert narr and narr[0]["day"] == day


def test_bash_no_credit_for_relative_path_outside_vault_without_cd(tmp_path, monkeypatch):
    """Item 3b (negative): bare "timeline/D.md" with cwd outside the vault AND no "cd
    <vault-path>" in the command → ambiguous, do NOT credit."""
    vault_root = tmp_path / "NordVault"; vault_root.mkdir()
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))
    day = "2026-09-10"
    _run_bash_post_tool_use(monkeypatch, vault_root, f"printf 'x' >> timeline/{day}.md",
                             cwd=str(tmp_path))
    assert not any(r.get("kind") == "narrative" for r in _narrative_recs(vault_root))


def test_narrative_not_satisfied_by_vault_log_command(tmp_path, monkeypatch):
    """`vault.py log ...` пишет только log.md (kind=log_entry) — это НЕ должно засчитываться
    за нарратив, даже если это единственное, что сессия сделала в vault."""
    vault_root = tmp_path / "NordVault"
    (vault_root / "projects" / "advisy").mkdir(parents=True)
    monkeypatch.setattr(vault, "VAULT_ROOT", vault_root)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vault_root / ".events.jsonl"))

    today = vault._today_local()
    sid = "sess-narr-log"
    start_epoch = int(time.time()) - 3600
    vault.emit_event({"kind": "commit", "slug": "advisy", "sha": "log1", "session_id": sid,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    vault.cmd_log("ops", "что-то", ["строка"], [], [], None, "advisy")

    _fake_session_env(monkeypatch, tmp_path, sid,
                       {"VAULT_SLUG": "advisy", "VAULT_SESSION_ID": sid,
                        "VAULT_START_EPOCH": str(start_epoch), "VAULT_CWD": str(tmp_path / "repo")})
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": sid})))
    import io as _io
    import contextlib
    buf = _io.StringIO()
    with contextlib.redirect_stdout(buf):
        vault.hook_stop()
    out = buf.getvalue()
    assert out.strip(), "log.md-only не должен засчитываться за нарратив"
    assert json.loads(out)["decision"] == "block"


# ---------- route mode (sessions at the notes root) ----------

def _route_vault(tmp_path, monkeypatch, router=True):
    root = tmp_path / "notes-root"
    (root / "sub").mkdir(parents=True)
    (root / "strat").mkdir()
    vr = tmp_path / "NordVault"
    (vr / "projects" / "strat").mkdir(parents=True)
    (vr / "projects" / "strat" / "_meta.yml").write_text(f"slug: strat\nrepo_paths:\n  - {root / 'strat'}\n")
    if router:
        (vr / "projects" / "_router.yml").write_text(f"router_paths:\n  - {root}\n")
    monkeypatch.setattr(vault, "VAULT_ROOT", vr)
    monkeypatch.setattr(vault, "JOURNAL_PATH", str(vr / ".events.jsonl"))
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(vault, "_session_state_path", lambda sid: state / f"{sid or 'unknown'}.env")
    return root, vr, state


def _start(monkeypatch, capsys, cwd, sid="s-route"):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"cwd": str(cwd), "session_id": sid})))
    assert vault.hook_session_start() == 0
    return capsys.readouterr().out


def test_route_mode_enabled_at_root_and_subdir(tmp_path, monkeypatch, capsys):
    root, vr, state = _route_vault(tmp_path, monkeypatch)
    for i, cwd in enumerate([root, root / "sub"]):
        sid = f"s-route-{i}"
        out = _start(monkeypatch, capsys, cwd, sid)
        ctx = json.loads(out)["hookSpecificOutput"]["additionalContext"]
        assert ctx.startswith("# Vault: режим маршрутизации по теме")
        assert str(vr.resolve()) in ctx
        env = (state / f"{sid}.env").read_text()
        assert "VAULT_MODE=route" in env and "VAULT_SLUG" not in env
    recs = [json.loads(l) for l in (vr / ".events.jsonl").read_text().splitlines()]
    assert recs[0]["kind"] == "session_start" and recs[0]["mode"] == "route" and recs[0]["slug"] == ""


def test_route_mode_project_match_wins(tmp_path, monkeypatch, capsys):
    root, vr, state = _route_vault(tmp_path, monkeypatch)
    out = _start(monkeypatch, capsys, root / "strat")
    assert "Активный проект: strat" in json.loads(out)["hookSpecificOutput"]["additionalContext"]
    assert "VAULT_MODE" not in (state / "s-route.env").read_text()


def test_route_mode_silent_without_router_yml(tmp_path, monkeypatch, capsys):
    root, vr, state = _route_vault(tmp_path, monkeypatch, router=False)
    assert _start(monkeypatch, capsys, root) == ""
    assert not list(state.iterdir())


def test_route_mode_uses_router_contract_when_present_and_fallback_otherwise(tmp_path, monkeypatch, capsys):
    root, vr, state = _route_vault(tmp_path, monkeypatch)
    ctx = json.loads(_start(monkeypatch, capsys, root))["hookSpecificOutput"]["additionalContext"]
    assert "_personal" in ctx and "--kind conversation" in ctx and "--slug" in ctx
    (vr / "_design").mkdir()
    (vr / "_design" / "router-contract.md").write_text("CUSTOM-ROUTER-CONTRACT")
    ctx = json.loads(_start(monkeypatch, capsys, root))["hookSpecificOutput"]["additionalContext"]
    assert "CUSTOM-ROUTER-CONTRACT" in ctx and "не найден" not in ctx


def test_route_mode_stop_and_post_tool_use_never_block(tmp_path, monkeypatch, capsys):
    root, vr, state = _route_vault(tmp_path, monkeypatch)
    _start(monkeypatch, capsys, root, "s-r")
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps({"session_id": "s-r"})))
    assert vault.hook_stop() == 0
    assert capsys.readouterr().out.strip() == ""
    payload = {"tool_name": "Bash", "cwd": str(root), "session_id": "s-r",
               "tool_input": {"command": "git commit -m x"}, "tool_response": {"stdout": "[main abc1234] x"}}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    assert vault.hook_post_tool_use() == 0
    assert capsys.readouterr().out.strip() == ""
    kinds = [json.loads(l)["kind"] for l in (vr / ".events.jsonl").read_text().splitlines()]
    assert "artifact" not in kinds and "commit" not in kinds


def test_route_mode_log_without_slug_errors_and_with_slug_works(tmp_path, monkeypatch, capsys):
    root, vr, state = _route_vault(tmp_path, monkeypatch)
    monkeypatch.chdir(root)
    rc = vault.cmd_log("conversation", "t", ["s"], [], [], None, None)
    assert rc != 0
    assert "--slug" in capsys.readouterr().err
    assert not (vr / "log.md").exists()
    rc = vault.cmd_log("conversation", "t", ["s"], [], [], None, "_personal")
    assert rc == 0 and (vr / "log.md").is_file()


def test_router_paths_scalar_flow_dot_and_tilde(tmp_path, monkeypatch):
    root, vr, state = _route_vault(tmp_path, monkeypatch)
    other = tmp_path / "unrelated"
    other.mkdir()
    monkeypatch.chdir(other)
    rf = vr / "projects" / "_router.yml"
    for body in ("router_paths: /a.b\n", "router_paths: [/a, /b]\n", "router_paths:\n  - .\n"):
        rf.write_text(body)
        assert vault.load_router_paths() == []
        assert not vault.in_router_root(str(other))
    rf.write_text("router_paths:\n  - ~/x\n")
    assert vault.load_router_paths() == [os.path.expanduser("~/x")]

"""Regression for executable git/gh configuration and unlisted subcommands."""
from tools.hh import deny_hook, orchestrator


def test_given_git_and_gh_escape_shapes_when_checked_then_denied():
    for command in (
        'gh alias set x "echo hello" --shell', 'gh extension list',
        'gh api --hostname evil.example /user', 'git -c core.sshCommand=x status',
        'git -c alias.status=!x status', 'git config --list',
        'git status --config=x', 'git log --exec=x', 'git diff -e',
        'git show core.pager', 'git status !x', 'gh pr view --exec=x',
    ):
        assert deny_hook.decide('Bash', {'command': command}, 'task') == 'deny', command


def test_given_explicit_read_pairs_when_checked_then_allowed():
    for command in ('gh pr view 1', 'gh pr list', 'gh pr checks 1',
                    'gh issue view 1', 'gh issue list'):
        assert deny_hook.decide('Bash', {'command': f'{command} -R Vostos007/hollywool-agents'}, 'task') is None, command
        assert f'Bash({command.rsplit(" ", 1)[0] if command.endswith(" 1") else command}:*)' in orchestrator.allowed_tools('task')


def test_git_and_gh_local_file_options_are_denied():
    for command in ('git', 'git status', 'git log --output=/tmp/x', 'git diff --no-index /a /b'):
        assert deny_hook.decide('Bash', {'command': command}, 'task') == 'deny'
    assert not any('Bash(git ' in x for a in ('task', 'report') for x in orchestrator.allowed_tools(a))
    for pair in ('pr view', 'pr list', 'pr checks', 'issue view', 'issue list'):
        for arg in ('--output=/tmp/x', '-o', '--template=@/tmp/x', '@/tmp/x'):
            assert deny_hook.decide('Bash', {'command': f'gh {pair} {arg}'}, 'task') == 'deny', (pair, arg)

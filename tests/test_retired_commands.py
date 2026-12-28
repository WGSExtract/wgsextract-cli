def test_shell_quoted_hash_does_not_hide_retired_command():
    from scripts.check_retired_commands import _scan_cli_caller_text

    assert _scan_cli_caller_text(
        "caller.sh", 'wgsextract --outdir "my #dir" align'
    ) == {"cli:align"}
    assert _scan_cli_caller_text("caller.sh", "wgsextract --help # align") == set()


def test_shell_wrapper_comment_apostrophe_keeps_retired_command():
    from scripts.check_retired_commands import _scan_cli_caller_text

    assert _scan_cli_caller_text(
        "caller.sh", "bash -c 'wgsextract --outdir out align' # don't cache"
    ) == {"cli:align"}

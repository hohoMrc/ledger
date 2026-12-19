import stat

from argon2 import PasswordHasher

from ledger.envfile import read_env, update_env


def test_update_keeps_other_lines_and_quotes_dollar(tmp_path):
    f = tmp_path / "ledger.env"
    f.write_text("# comment\nTZ=Asia/Taipei\nLEDGER_SESSION_SECRET='abc'\nINVOICE_MCP_TOKEN=\nLEDGER_PASSWORD_HASH=\n")
    h = PasswordHasher().hash("long enough pw")
    update_env(f, {"INVOICE_MCP_TOKEN": "inv_x", "LEDGER_PASSWORD_HASH": h, "LINE_USER_ID": "U1"})
    text = f.read_text()
    assert text.startswith("# comment\nTZ=Asia/Taipei\nLEDGER_SESSION_SECRET='abc'\n")
    assert f"LEDGER_PASSWORD_HASH='{h}'" in text and text.endswith("LINE_USER_ID='U1'\n")
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    values = read_env(f)
    assert values["LEDGER_PASSWORD_HASH"] == h and values["INVOICE_MCP_TOKEN"] == "inv_x"
    assert PasswordHasher().verify(values["LEDGER_PASSWORD_HASH"], "long enough pw")


def test_configure_with_line_from_and_skips(tmp_path, monkeypatch, capsys):
    from ledger import cli
    env = tmp_path / "ledger.env"
    env.write_text("LINE_CHANNEL_ACCESS_TOKEN=\nLINE_USER_ID=\n")
    old = tmp_path / "old.env"
    old.write_text("LINE_CHANNEL_ACCESS_TOKEN=tok-secret-value\nALLOWED_LINE_USER_ID=U0123\n")
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "")
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    assert cli.main(["configure", "--env", str(env), "--line-from", str(old)]) == 0
    assert read_env(env) == {"LINE_CHANNEL_ACCESS_TOKEN": "tok-secret-value", "LINE_USER_ID": "U0123"}
    assert "tok-secret-value" not in capsys.readouterr().out

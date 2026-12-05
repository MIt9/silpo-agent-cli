import time

from silpo_agent.auth import MCPClient, TokenStore
from silpo_agent.cli import main


def test_login_saves_token_without_printing_it(tmp_path):
    store = TokenStore(file_path=str(tmp_path / "token.json"))
    token = {"access_token": "private-value", "expires_at": time.time() + 3600}
    client = MCPClient(token_store=store, login=lambda: token)
    output = []
    assert main(["login"], client=client, print_fn=output.append) == 0
    assert store.load() == token
    assert all("private-value" not in line for line in output)


def test_logout_clears_token_and_memory_only(tmp_path):
    store = TokenStore(file_path=str(tmp_path / "token.json"))
    other_data = tmp_path / "reorder_log.json"
    other_data.write_text("keep")
    token = {"access_token": "private-value", "expires_at": time.time() + 3600}
    client = MCPClient(token_store=store, login=lambda: token)
    client.authenticate()
    assert main(["logout"], client=client, print_fn=lambda _: None) == 0
    assert store.load() is None
    assert client._cached_token is None
    assert other_data.read_text() == "keep"
    assert main(["logout"], client=client, print_fn=lambda _: None) == 0


def test_login_replaces_unexpired_token(tmp_path):
    store = TokenStore(file_path=str(tmp_path / "token.json"))
    store.save({"access_token": "private-value", "expires_at": time.time() + 3600})
    replacement = {"access_token": "replacement", "expires_at": time.time() + 3600}
    client = MCPClient(token_store=store, login=lambda: replacement)
    assert main(["login"], client=client, print_fn=lambda _: None) == 0
    assert store.load() == replacement

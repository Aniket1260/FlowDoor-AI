from app.agent.intent import translate_request


def test_explicit_conversational_actions():
    assert translate_request("Search for more jobs and all") == "find"
    assert translate_request("Find 5 jobs") == "find 5"
    assert translate_request("Set my locations to Pune, Remote") == "filter locations Pune, Remote"
    assert translate_request("Set my search preference to remote only") == "filter remote on"
    assert translate_request("Don't search for more jobs") is None
    assert translate_request("Can you search for more jobs?") is None

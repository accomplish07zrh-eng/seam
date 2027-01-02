from seam.redact import redact_api_payload


def test_resent_history_is_scrubbed_the_same_every_time():
    text = "password = " + "k9" * 12
    body = {"input": [{"type": "function_call_output", "call_id": "c1", "output": text}]}
    first, hits = redact_api_payload(body)
    hits.append("caller's own note")
    again, repeated = redact_api_payload(body)
    assert text not in str(first) and again == first
    assert repeated == hits[:-1] and repeated

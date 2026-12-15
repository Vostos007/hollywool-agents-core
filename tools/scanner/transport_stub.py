"""Transport adapter for the attention outbox. DISABLED by default.

Draft lane: this adapter never sends, never ACKs, never consumes another
inbox and never launches agents. It only marks the seam where a real,
separately approved transport will plug in. `send` refuses unless a test
explicitly flips `enabled`, and even then it refuses a real send.
"""


class StubTransport:
    enabled = False

    def __init__(self, config=None):
        self.config = dict(config or {})

    def send(self, entry):
        if not self.enabled:
            return {'sent': False, 'reason': 'transport_disabled', 'effect_id': entry.get('effect_id')}
        raise RuntimeError('stub_transport_has_no_real_send')


def build_transport(config):
    return StubTransport((config or {}).get('transport'))

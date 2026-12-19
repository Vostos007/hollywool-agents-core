# Coordinator notification delivery

`coordinator_delivery.py` stores v2 event state and keeps legacy aliases for
older readers. While the v2 reader is in use, an `uncertain` event without a
`message_id` is not sent again unless absence of the original effect is
confirmed.

## Accepted rollback limitation

Rolling the code back to a pre-B reader can cause one duplicate notification to
the coordinator: that reader does not recognize the `uncertain` alias and may
send the event once more. The owner accepted this as a notification duplicate;
it does not repeat a financial or production action. This limitation is
intentional and no further code change is authorized for it.

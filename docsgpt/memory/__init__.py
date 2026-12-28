"""An agent's automatic memory: what it saves to its Memory tool by itself.

Two triggers, each a switch in ``agents.config.memory``:

* a finished turn (``update_after_conversation``): :func:`docsgpt.memory.capture.queue_turn`, in the
  transaction that saves the answer;
* a compression (``save_before_compression``): :func:`docsgpt.memory.capture.capture_messages`, committed before
  the summary's model call.

Both store the original text in ``memory_updates`` first and only then queue a Celery task, so the task's message
can be lost: the beat sweep queues every row left behind again. The task (:mod:`docsgpt.memory.processor`) has a
model propose changes (:mod:`docsgpt.memory.extraction`), checks them, and writes them together with the row's
progress in one transaction. Nothing here runs a model call in the answer's path, and a failure here never reaches it.
"""

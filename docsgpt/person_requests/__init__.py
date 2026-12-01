"""Person requests: a run stops and asks people, and the first answer decides how it goes on.

A request is one ``person_requests`` row (migration 0069). An Ask a Person
workflow step makes one of kind ``step``; a tool call waiting for approval
with nobody in the chat makes one of kind ``tool``. The code name is
``person_request`` (a module called ``requests`` would shadow the HTTP
library); people read "request".

Modules:

* ``asked``: who is asked (:func:`~docsgpt.person_requests.asked.resolve_asked`), who may still answer
  (:func:`~docsgpt.person_requests.asked.may_answer`) and who may read one.
* ``service``: :func:`~docsgpt.person_requests.service.create_request`, and the answer side:
  ``answer_request``, ``cancel_request`` and the expiry sweep's ``expire_overdue_requests``.
* ``notices``: the ``request.*`` events and the "Waiting for you" notification.
* ``serialize``: the API detail, per viewer.
* ``state``: what an answer puts in the run's state, and the checks on filled-in values.

The table itself is read and written through
``docsgpt.storage.db.repositories.person_requests.PersonRequestsRepository``.
"""

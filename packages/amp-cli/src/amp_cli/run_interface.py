"""The version of the run interface the ``amp`` command speaks (docs/run-interface.md).

Every request to the sandbox service goes to a path below it. A service that does not speak
this version refuses the request and names those it speaks.
"""

from amp_sandbox.backend import RunStatus

RUN_INTERFACE = "/v1"

#: The statuses a run can have (docs/run-interface.md, "Statuses"): agent-microbox's own, and
#: the three of the service.
RUN_STATUSES = ("running", *(status.label for status in RunStatus), "stopped", "killed")

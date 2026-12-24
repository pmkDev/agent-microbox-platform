"""The version of the run interface the ``amp`` command speaks (docs/run-interface.md).

Every request to the sandbox service goes to a path below it. A service that does not speak
this version refuses the request and names those it speaks.
"""

RUN_INTERFACE = "/v1"

# Copyright 2026 The thingctx Authors
# SPDX-License-Identifier: Apache-2.0
"""The gateway half of the conformance kit, checked against itself.

`thingctx.testing` exists so a third party can prove a binding satisfies the
contract. The gateway half of that kit had no tests, so the thing that checks
other people's drivers was itself unchecked: a clause that stopped firing would
hand out conformance to a driver that breaks it. All offline, no transport.
"""

from __future__ import annotations

import pytest

from thingctx.testing import (
    assert_gateway_binding_contract,
    gateway_binding_capabilities,
)


class _Driver:
    """The smallest driver the contract accepts: no optional capability."""

    scheme = "bus"

    def project_forms(self, thing, affordance, op):
        return []

    async def serve(self, engine):
        return None

    async def aclose(self):
        return None


def test_a_minimal_driver_conforms_and_advertises_nothing():
    driver = _Driver()

    assert_gateway_binding_contract(driver)

    assert gateway_binding_capabilities(driver) == {
        "request_reply": False,
        "event_mirroring": False,
        "pubsub_only": False,
        "announces": False,
        "qos_aware": False,
        "declares_security": False,
        "declares_uri_variables": False,
    }


def test_a_driver_missing_the_core_members_is_refused():
    class NoServe(_Driver):
        serve = None

    with pytest.raises(AssertionError, match="must expose scheme, project_forms, serve, aclose"):
        assert_gateway_binding_contract(NoServe())


@pytest.mark.parametrize("scheme", ["", 7])
def test_a_driver_must_name_a_non_empty_scheme(scheme):
    class BadScheme(_Driver):
        pass

    BadScheme.scheme = scheme

    with pytest.raises(AssertionError, match="non-empty scheme"):
        assert_gateway_binding_contract(BadScheme())


def test_project_forms_must_be_callable():
    class NotCallable(_Driver):
        project_forms = 42

    with pytest.raises(AssertionError, match="project_forms must be callable"):
        assert_gateway_binding_contract(NotCallable())


def test_project_forms_must_be_synchronous():
    # It builds forms; doing I/O there would make projection async for everyone.
    class AsyncProject(_Driver):
        async def project_forms(self, thing, affordance, op):
            return []

    with pytest.raises(AssertionError, match="project_forms must be synchronous"):
        assert_gateway_binding_contract(AsyncProject())


def test_serve_must_be_async():
    class SyncServe(_Driver):
        def serve(self, engine):
            return None

    with pytest.raises(AssertionError, match=r"serve\(\) must be async"):
        assert_gateway_binding_contract(SyncServe())


def test_aclose_must_be_async():
    class SyncClose(_Driver):
        def aclose(self):
            return None

    with pytest.raises(AssertionError, match=r"aclose\(\) must be async"):
        assert_gateway_binding_contract(SyncClose())


def test_request_reply_reply_must_be_async():
    class BadReply(_Driver):
        def reply(self, request, result):
            return None

    with pytest.raises(AssertionError, match=r"reply\(\) must be async"):
        assert_gateway_binding_contract(BadReply())


def test_event_mirroring_mirror_event_must_be_async():
    class BadMirror(_Driver):
        def mirror_event(self, thing_slug, event, payload):
            return None

    with pytest.raises(AssertionError, match=r"mirror_event\(\) must be async"):
        assert_gateway_binding_contract(BadMirror())


def test_announce_and_reap_are_checked_together():
    class HalfAnnounced(_Driver):
        async def announce(self, engine):
            return None

        def reap(self):
            return None

    with pytest.raises(AssertionError, match=r"reap\(\) must be async"):
        assert_gateway_binding_contract(HalfAnnounced())


def test_qos_quality_terms_must_be_synchronous():
    class AsyncQoS(_Driver):
        async def quality_terms(self):
            return ()

    with pytest.raises(AssertionError, match="quality_terms must be synchronous"):
        assert_gateway_binding_contract(AsyncQoS())


def test_empty_security_definitions_declare_nothing_and_are_legal():
    class DeclaresNothing(_Driver):
        def security_definitions(self):
            return {}

    assert_gateway_binding_contract(DeclaresNothing())


@pytest.mark.parametrize("definitions", [{"sec": {}}, {"sec": "nosec"}, []])
def test_security_definitions_must_name_a_scheme_per_entry(definitions):
    class BadSecurity(_Driver):
        def security_definitions(self):
            return definitions

    with pytest.raises(AssertionError, match="map names to TD security scheme objects"):
        assert_gateway_binding_contract(BadSecurity())


def test_uri_variables_reject_object_and_array_schemas():
    class Nested(_Driver):
        def uri_variables(self):
            return {"caller": {"type": "array"}}

    with pytest.raises(AssertionError, match="not objects or arrays"):
        assert_gateway_binding_contract(Nested())


def test_uri_variables_must_be_synchronous():
    class AsyncVars(_Driver):
        async def uri_variables(self):
            return {}

    with pytest.raises(AssertionError, match="uri_variables must be synchronous"):
        assert_gateway_binding_contract(AsyncVars())


def test_capabilities_follow_the_protocols_a_driver_implements():
    class FullDriver(_Driver):
        is_pubsub_only = True

        async def reply(self, request, result):
            return None

        async def mirror_event(self, thing_slug, event, payload):
            return None

        async def announce(self, engine):
            return None

        async def reap(self):
            return None

        def quality_terms(self):
            return ("mqv:qos",)

        def security_definitions(self):
            return {"sec": {"scheme": "nosec"}}

        def uri_variables(self):
            return {"caller": {"type": "string"}}

    assert_gateway_binding_contract(FullDriver())

    assert all(gateway_binding_capabilities(FullDriver()).values())

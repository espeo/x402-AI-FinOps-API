"""The served API against its contract, openapi.yaml (SPEC §4.1: `/openapi.json` must match it).

Three checks: `/openapi.json` serves openapi.yaml itself, for the routes available now; the routes
the code declares (FastAPI's own generated document) have the same parameters and response schemas
as openapi.yaml; and real responses, headers included, validate against openapi.yaml's schemas.
"""

import base64
import json

import httpx
import pytest
import yaml
from fastapi.openapi.utils import get_openapi
from fastapi.testclient import TestClient
from openapi_schema_validator import OAS31Validator
from openapi_spec_validator import validate
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

import app.main
from app.estimate import EstimateRequest, StubEstimateService
from app.main import create_app
from app.value import ValueRequest
from fakes import FIXTURE_ESTIMATE, FIXTURE_VALUE, NETWORK, PAY_TO, ROOT, USDC, payment_header, settle_failure

CONTRACT = yaml.safe_load((ROOT / "openapi.yaml").read_text())
SAMPLES = {k: v for k, v in json.loads((FIXTURE_ESTIMATE / "samples.json").read_text()).items() if k != "_comment"}
VALUE_SAMPLES = {k: v for k, v in json.loads((FIXTURE_VALUE / "samples.json").read_text()).items() if k != "_comment"}
REGISTRY = Registry().with_resource("urn:contract", Resource.from_contents(CONTRACT, DRAFT202012))
METHODS = {"get", "post", "put", "patch", "delete"}
# What a declared schema must share with the contract. Titles, descriptions and formats are
# documentation, so they may differ.
KEYWORDS = ("type", "enum", "const", "minimum", "maximum", "minLength", "maxLength", "pattern", "default")


def operations(spec: dict) -> dict[str, dict]:
    return {
        f"{method.upper()} {path}": operation
        for path, item in spec["paths"].items()
        for method, operation in item.items()
        if method in METHODS
    }


def normalize(schema: dict, components: dict) -> dict:
    """The keywords that matter, with `$ref`s resolved and pydantic's `X | None` written as OpenAPI 3.1 does."""
    if "$ref" in schema:
        return normalize(components[schema["$ref"].rsplit("/", 1)[-1]], components)
    if "allOf" in schema:  # an object extending another, as ListCostByClass does
        merged = {"properties": {}, "required": set()}
        for part in (normalize(s, components) for s in schema["allOf"]):
            merged |= {k: v for k, v in part.items() if k not in merged}
            merged["properties"] |= part.get("properties", {})
            merged["required"] |= part.get("required", set())
        return merged
    if "anyOf" in schema:
        (variant,) = [s for s in schema["anyOf"] if s.get("type") != "null"]
        inner = normalize(variant | {k: v for k, v in schema.items() if k != "anyOf"}, components)
        return inner | {"type": [inner["type"], "null"]}
    out = {k: schema[k] for k in KEYWORDS if k in schema}
    if "required" in schema:
        out["required"] = set(schema["required"])
    if "properties" in schema:
        out["properties"] = {name: normalize(s, components) for name, s in schema["properties"].items()}
    if "items" in schema:
        out["items"] = normalize(schema["items"], components)
    return out


def differences(declared: dict, contract: dict, where: str) -> list[str]:
    """How a declared schema departs from the contract. It may require more fields, never fewer."""
    found = [
        f"{where} {key}: declared {declared.get(key)!r}, contract {contract.get(key)!r}"
        for key in KEYWORDS
        if declared.get(key) != contract.get(key)
    ]
    if missing := contract.get("required", set()) - declared.get("required", set()):
        found.append(f"{where}: the contract requires {sorted(missing)}, the declared schema doesn't")
    declared_properties, contract_properties = declared.get("properties", {}), contract.get("properties", {})
    if declared_properties.keys() != contract_properties.keys():
        found.append(
            f"{where} properties: declared {sorted(declared_properties)}, contract {sorted(contract_properties)}"
        )
    for name in declared_properties.keys() & contract_properties.keys():
        found += differences(declared_properties[name], contract_properties[name], f"{where}.{name}")
    if "items" in declared or "items" in contract:
        found += differences(declared.get("items", {}), contract.get("items", {}), f"{where}[]")
    return found


def assert_valid(instance, *pointer: str) -> None:
    """Validate against the schema at `pointer` in openapi.yaml, e.g. ("components", "schemas", "Meta")."""
    escaped = "/".join(part.replace("~", "~0").replace("/", "~1") for part in pointer)
    validator = OAS31Validator(
        {"$ref": f"urn:contract#/{escaped}"}, registry=REGISTRY, format_checker=OAS31Validator.FORMAT_CHECKER
    )
    validator.validate(instance)


def decoded(header: str) -> dict:
    return json.loads(base64.b64decode(header))


@pytest.fixture
def served(client) -> dict:
    return client.get("/openapi.json").json()


@pytest.fixture
def declared(client) -> dict:
    """FastAPI's own document for the routes the code declares. /openapi.json serves openapi.yaml instead."""
    return get_openapi(title=client.app.title, version=client.app.version, routes=client.app.routes)


# ---------- /openapi.json is openapi.yaml ----------


def test_served_document_is_the_contract(served):
    """§4.1: /docs shows openapi.yaml's own descriptions and examples, for every route."""
    assert served == {k: v for k, v in CONTRACT.items() if k != "servers"}  # /docs calls the host it was loaded from
    validate(served)


def test_a_route_switched_off_is_left_out_of_the_documents(monkeypatch, facilitator):
    """§4.1: a route /v1/meta lists as not available, and the schemas only it uses, leave /docs."""
    monkeypatch.setattr(app.main, "ESTIMATE_AVAILABLE", False)
    with TestClient(create_app(estimate=StubEstimateService())) as client:
        meta = client.get("/v1/meta").json()
        served = client.get("/openapi.json").json()
        declared = get_openapi(title=client.app.title, version=client.app.version, routes=client.app.routes)

    assert [f"{r['method']} {r['path']}" for r in meta["routes"] if not r["available"]] == ["POST /v1/estimate"]
    available = operations(CONTRACT).keys() - {"POST /v1/estimate"}
    assert operations(served).keys() == operations(declared).keys() == available
    schemas = served["components"]["schemas"]
    assert {"EstimateRequest", "EstimateResponse", "ModelBreakdown"}.isdisjoint(schemas)
    # The value route still uses the estimate's inputs and the usage profile.
    assert {"Meta", "TokenPriceSnapshot", "PaymentRequired", "SettlementResponse", "ValueResponse", "UsageProfile"} <= (
        schemas.keys()
    )
    validate(served)


def test_docs_page_loads_the_served_document(client):
    page = client.get("/docs")

    assert page.status_code == 200
    assert "/openapi.json" in page.text


# ---------- the declared routes against openapi.yaml ----------


def test_declared_routes_are_the_contract(client, declared):
    """§4.1 the routes match openapi.yaml, and /v1/meta lists every paid route as available."""
    assert all(route["available"] for route in client.get("/v1/meta").json()["routes"])
    assert operations(declared).keys() == operations(CONTRACT).keys()


def test_declared_operations_match_the_contract(declared):
    """§4.1: operation ids, tags and summaries."""
    contract = operations(CONTRACT)
    for name, operation in operations(declared).items():
        for key in ("operationId", "tags", "summary"):
            assert operation[key] == contract[name][key], f"{name} {key}"


def test_declared_query_parameters_match_the_contract(declared):
    """§4.1, §4.2 query parameters: names, required flags and constraints."""

    def parameters(operation: dict, components: dict) -> dict:
        found = {}
        for parameter in operation.get("parameters", []):
            schema = normalize(parameter["schema"], components)
            if isinstance(schema.get("type"), list):  # an optional query parameter can't be null
                (schema["type"],) = [t for t in schema["type"] if t != "null"]
            found[(parameter["in"], parameter["name"])] = (parameter.get("required", False), schema)
        return found

    contract = operations(CONTRACT)
    for name, operation in operations(declared).items():
        declared_parameters = parameters(operation, declared["components"]["schemas"])
        assert declared_parameters == parameters(contract[name], CONTRACT["components"]["schemas"]), name


def test_declared_response_schemas_match_the_contract(declared):
    """§4.1: the 200 body of each route. Inline schemas (/health) are checked by the response tests below."""
    contract = operations(CONTRACT)
    found = []
    for name, operation in operations(declared).items():
        declared_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
        if "$ref" not in declared_schema:
            continue
        contract_schema = contract[name]["responses"]["200"]["content"]["application/json"]["schema"]
        found += differences(
            normalize(declared_schema, declared["components"]["schemas"]),
            normalize(contract_schema, CONTRACT["components"]["schemas"]),
            name,
        )
    assert found == []


def test_contract_prices_match_what_the_server_charges(client):
    """§2 prices per route: openapi.yaml's `x-x402`, /v1/meta and the 402 all agree."""
    contract = operations(CONTRACT)
    for route in client.get("/v1/meta").json()["routes"]:
        terms = contract[f"{route['method']} {route['path']}"]["x-x402"]
        assert (route["price_usd"], route["amount"]) == (terms["price_usd"], terms["amount"])
        assert (terms["scheme"], terms["network"], terms["asset"]) == ("exact", NETWORK, USDC)

    for name in ("GET /v1/token-prices", "POST /v1/estimate", "POST /v1/value"):
        method, path = name.split(" ", 1)
        (accepted,) = decoded(client.request(method, path).headers["payment-required"])["accepts"]
        terms = contract[name]["x-x402"]
        assert {k: accepted[k] for k in ("scheme", "network", "asset", "amount")} == {
            k: terms[k] for k in ("scheme", "network", "asset", "amount")
        }, name


# ---------- real responses against openapi.yaml ----------


def test_free_responses_follow_the_contract(client):
    """§4.1 /health and /v1/meta."""
    assert_valid(client.get("/health").json(), "paths", "/health", "get", "responses", "200", "content",
                 "application/json", "schema")  # fmt: skip
    assert_valid(client.get("/v1/meta").json(), "components", "schemas", "Meta")


def test_paid_responses_follow_the_contract(client):
    """§4.2 response and `Snapshot-Date`, §3 PAYMENT-REQUIRED and PAYMENT-RESPONSE."""
    unpaid = client.get("/v1/token-prices")
    assert_valid(unpaid.json(), "components", "schemas", "ErrorMessage")
    assert_valid(decoded(unpaid.headers["payment-required"]), "components", "schemas", "PaymentRequired")

    paid = client.get("/v1/token-prices", headers=payment_header(client))
    assert paid.status_code == 200
    assert_valid(paid.json(), "components", "schemas", "TokenPriceSnapshot")
    assert_valid(decoded(paid.headers["payment-response"]), "components", "schemas", "SettlementResponse")
    assert_valid(paid.headers["snapshot-date"], "paths", "/v1/token-prices", "get", "responses", "200", "headers",
                 "Snapshot-Date", "schema")  # fmt: skip


def test_error_responses_follow_the_contract(client, facilitator, snapshot_dir):
    """§5: the 402 of a failed settlement, 422, 502 and 503 bodies."""
    facilitator.settle.respond(json=settle_failure("invalid_exact_evm_insufficient_balance"))
    failed = client.get("/v1/token-prices", headers=payment_header(client))
    assert failed.status_code == 402
    assert_valid(failed.json(), "components", "schemas", "ErrorMessage")
    assert_valid(decoded(failed.headers["payment-response"]), "components", "schemas", "SettlementResponse")

    invalid = client.get("/v1/token-prices?include_stale=maybe", headers=payment_header(client))
    assert invalid.status_code == 422
    assert_valid(invalid.json(), "components", "schemas", "HTTPValidationError")

    facilitator.verify.respond(text="<html>bad gateway</html>")
    bad_gateway = client.get("/v1/token-prices", headers=payment_header(client))
    assert bad_gateway.status_code == 502
    assert_valid(bad_gateway.json(), "components", "schemas", "ErrorMessage")

    facilitator.verify.respond(json={"isValid": True})
    for path in snapshot_dir.iterdir():
        path.unlink()
    unavailable = client.get("/v1/token-prices", headers=payment_header(client))
    assert unavailable.status_code == 503
    assert_valid(unavailable.json(), "components", "schemas", "ErrorMessage")


def test_empty_token_price_result_follows_the_contract(client, facilitator):
    """§4.2, review F3: filters that match nothing get the contract's 404, and nothing settles."""
    empty = client.get("/v1/token-prices?vendor=nosuchvendor", headers=payment_header(client))

    assert empty.status_code == 404
    assert_valid(empty.json(), "components", "schemas", "NoPricesMatch")
    assert "404" in CONTRACT["paths"]["/v1/token-prices"]["get"]["responses"]
    assert not facilitator.settle.called


def test_unconfirmed_settlement_follows_the_contract(client, facilitator):
    """§5 402 (settlement unconfirmed): the body names the payment to check, and the header says why."""
    facilitator.settle.side_effect = httpx.ReadTimeout("facilitator did not answer in time")
    unconfirmed = client.get("/v1/token-prices", headers=payment_header(client))

    assert unconfirmed.status_code == 402
    assert_valid(unconfirmed.json(), "components", "schemas", "SettlementUnconfirmed")
    assert_valid(
        unconfirmed.json(), "components", "responses", "PaymentRequired", "content", "application/json", "schema"
    )
    assert_valid(decoded(unconfirmed.headers["payment-response"]), "components", "schemas", "SettlementResponse")
    assert set(unconfirmed.json()) == set(CONTRACT["components"]["schemas"]["SettlementUnconfirmed"]["properties"])


# ---------- POST /v1/estimate and /v1/value against openapi.yaml ----------


@pytest.mark.parametrize(("model", "name"), [(EstimateRequest, "EstimateRequest"), (ValueRequest, "ValueRequest")])
def test_request_models_match_the_contract(model, name):
    """§4.3, §4.4 request rules: the model each route validates with, against openapi.yaml's schema."""
    declared = model.model_json_schema()

    assert (
        differences(
            normalize(declared, declared["$defs"]),
            normalize(CONTRACT["components"]["schemas"][name], CONTRACT["components"]["schemas"]),
            name,
        )
        == []
    )


def test_estimate_responses_follow_the_contract(client, facilitator):
    """§4.3 response and `Price-Book-Version` for the three fixed samples; §5 422, 502 and 503 bodies."""
    for name, sample in SAMPLES.items():
        paid = client.post("/v1/estimate", json=sample, headers=payment_header(client, "POST /v1/estimate"))
        assert paid.status_code == 200, name
        assert_valid(paid.json(), "components", "schemas", "EstimateResponse")
        assert_valid(paid.headers["price-book-version"], "paths", "/v1/estimate", "post", "responses", "200",
                     "headers", "Price-Book-Version", "schema")  # fmt: skip

    unpaid = client.post("/v1/estimate", json=SAMPLES["default"])
    assert_valid(decoded(unpaid.headers["payment-required"]), "components", "schemas", "PaymentRequired")

    invalid = client.post("/v1/estimate", json={"team_size": 0}, headers=payment_header(client, "POST /v1/estimate"))
    assert invalid.status_code == 422
    assert_valid(invalid.json(), "components", "schemas", "HTTPValidationError")


def test_value_responses_follow_the_contract(client, facilitator):
    """§4.4 response and `Price-Book-Version` for the fixed samples; §5 422 body."""
    for name, sample in VALUE_SAMPLES.items():
        paid = client.post("/v1/value", json=sample, headers=payment_header(client, "POST /v1/value"))
        assert paid.status_code == 200, name
        assert_valid(paid.json(), "components", "schemas", "ValueResponse")
        assert_valid(paid.headers["price-book-version"], "paths", "/v1/value", "post", "responses", "200",
                     "headers", "Price-Book-Version", "schema")  # fmt: skip

    unpaid = client.post("/v1/value", json=VALUE_SAMPLES["default"])
    assert_valid(decoded(unpaid.headers["payment-required"]), "components", "schemas", "PaymentRequired")

    invalid = client.post("/v1/value", json={"team_size": 6}, headers=payment_header(client, "POST /v1/value"))
    assert invalid.status_code == 422
    assert_valid(invalid.json(), "components", "schemas", "HTTPValidationError")


def test_contract_examples_are_valid_value_requests():
    """§4.4: every request example in openapi.yaml passes the route's own validation."""
    examples = CONTRACT["paths"]["/v1/value"]["post"]["requestBody"]["content"]["application/json"]["examples"]
    assert examples
    for example in examples.values():
        ValueRequest.model_validate_json(json.dumps(example["value"]))  # raises if the example is invalid


# ---------- §4.1 free routes ----------


def test_free_routes_need_no_payment(client, facilitator):
    """§4.1 free routes, §3 "Free routes never go through the middleware's payment path"."""
    assert client.get("/health").json() == {"status": "ok"}
    for path in ("/v1/meta", "/openapi.json", "/docs", "/guide", "/guide.md", "/buy", "/buy.js", "/buy/models.json"):
        response = client.get(path)
        assert response.status_code == 200, path
        assert "payment-required" not in response.headers
    assert not facilitator.verify.called
    assert not facilitator.settle.called


def test_meta_shows_what_each_route_costs(client):
    """§4.1 /v1/meta, §2 payment settings and prices."""
    meta = client.get("/v1/meta").json()

    assert {k: meta[k] for k in ("service", "api_version", "network", "asset", "pay_to")} == {
        "service": "Espeo AI SDLC Cost API",
        "api_version": "v1",
        "network": NETWORK,
        "asset": USDC,
        "pay_to": PAY_TO,
    }
    routes = {f"{r['method']} {r['path']}": r for r in meta["routes"]}
    assert {k: routes["GET /v1/token-prices"][k] for k in ("price_usd", "amount", "available")} == {
        "price_usd": "0.01",
        "amount": "10000",
        "available": True,
    }
    for route, price, amount in (("POST /v1/estimate", "0.05", "50000"), ("POST /v1/value", "0.06", "60000")):
        assert {k: routes[route][k] for k in ("price_usd", "amount", "available")} == {
            "price_usd": price,
            "amount": amount,
            "available": True,
        }, route
    assert meta["snapshot_date"] == "2026-11-19"
    # The stub's (tests/test_estimate.py has /v1/meta without an estimate service, and with the internal one).
    assert (meta["price_book_version"], meta["profile_id"]) == ("anthropic-2026-11-16", "illustrative-sample-v1")
    assert meta["evidence_version"] == "public-2026-11-12"


def test_meta_without_a_snapshot_shows_no_date(client, snapshot_dir):
    """§4.1 /v1/meta stays up when no snapshot can be loaded."""
    for path in snapshot_dir.iterdir():
        path.unlink()

    response = client.get("/v1/meta")

    assert response.status_code == 200
    assert response.json()["snapshot_date"] is None

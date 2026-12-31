"""TypeScript / JavaScript index on tree-sitter: entrypoints, calls, walk order, shapes, imports, fallback."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from prtrail.engine import tsgraph
from prtrail.engine.graph import assign_lines, plan_walk
from prtrail.engine.tsgraph import TsIndex
from prtrail.engine.tsimports import Resolver, strip_jsonc
from prtrail.engine.tsregex import RegexTsIndex

FIXTURE = Path(__file__).parent / "fixtures" / "ts_shop"
FILES = sorted(p.relative_to(FIXTURE).as_posix() for p in FIXTURE.rglob("*") if p.is_file())


def _read(f):
    p = FIXTURE / f
    return p.read_text(encoding="utf-8") if p.is_file() else None


def _build(files=None, **kw):
    return TsIndex.build(_read, files or FILES, all_files=FILES, **kw)


@pytest.fixture()
def no_tree_sitter(monkeypatch):
    """Make ``import tree_sitter`` fail, as after a broken install."""
    tsgraph.reset_parser_cache()
    monkeypatch.setitem(sys.modules, "tree_sitter", None)
    yield
    monkeypatch.delitem(sys.modules, "tree_sitter", raising=False)
    tsgraph.reset_parser_cache()


def _targets(idx, uid):
    return [t for c in idx.graph.units[uid].calls for t in c.targets]


def test_fixture_uses_tree_sitter_and_finds_every_entrypoint():
    idx = _build()
    assert idx.parser == "tree-sitter" and not idx.fallback_reason and not idx.errors
    eps = {e.label: e for e in idx.graph.entrypoints}
    expect = {
        "POST /api/orders": ("src/controllers/orders.controller.ts::createOrder", "express"),
        "GET /api/orders/:id": ("src/controllers/orders.controller.ts::getOrder", "express"),
        "GET /api/orders/[id]": ("app/api/orders/[id]/route.ts::GET", "nextjs"),
        "PATCH /api/orders/[id]": ("app/api/orders/[id]/route.ts::PATCH", "nextjs"),
        "GET /api/health": ("pages/api/health.ts::handler", "nextjs"),
        "POST server action placeOrder": ("app/actions.ts::placeOrder", "nextjs"),
        "POST /v1/items": ("src/nest/items.controller.ts::ItemsController.create", "nestjs"),
        "GET /v1/items/:id": ("src/nest/items.controller.ts::ItemsController.find", "nestjs"),
        "GET /users": ("legacy/users.js::listUsers", "express"),
    }
    for label, (uid, fw) in expect.items():
        assert label in eps, label
        assert (eps[label].unit_id, eps[label].framework) == (uid, fw), label
    consumer = eps['ItemsController.onCreated on "item.created"']
    assert consumer.kind == "consumer" and consumer.topic == "item.created"
    # a React component that calls fetch and a server action is not an entrypoint
    assert not any("OrderButton" in e.unit_id for e in idx.graph.entrypoints)
    assert ("app/actions.ts::placeOrder", "exact") in _targets(idx, "app/components/OrderButton.tsx::OrderButton")


def test_calls_resolve_through_imports_barrels_paths_injection_and_require():
    idx = _build()
    # tsconfig "@/*" path + barrel index re-export + exported instance of a class
    assert _targets(idx, "src/controllers/orders.controller.ts::createOrder") == [
        ("src/services/order.service.ts::OrderService.create", "likely")]
    # this.method and a constructor parameter property typed with an imported class
    assert _targets(idx, "src/services/order.service.ts::OrderService.create") == [
        ("src/services/order.service.ts::OrderService.checkItems", "likely"),
        ("src/repos/order.repo.ts::OrderRepo.insert", "likely")]
    # NestJS injection: this.items.create() on ItemsService
    assert _targets(idx, "src/nest/items.controller.ts::ItemsController.create") == [
        ("src/nest/items.service.ts::ItemsService.create", "likely")]
    # CommonJS: const db = require('./db'); db.all() with exports.all = function ...
    assert _targets(idx, "legacy/users.js::listUsers") == [("legacy/db.js::all", "exact")]
    # decorators are part of the unit, so the step shows them
    create = idx.graph.units["src/nest/items.controller.ts::ItemsController.create"]
    assert create.decorators == ["@Post()"] and create.start == 10
    assert create.params[0].default_call == "Body" and create.params[0].annotation == "CreateItemDto"


def test_request_shapes_from_zod_ts_types_and_dto_classes():
    eps = {e.label: e for e in _build().graph.entrypoints}
    post = eps["POST /api/orders"]
    assert post.shape_source == "zod schema CreateOrderSchema"
    assert '"email": "user@example.com"' in post.input_shape and "note (string), optional" in post.input_shape
    patch = eps["PATCH /api/orders/[id]"]
    assert patch.shape_source == "TS type UpdateOrderBody"
    assert '"note"' in patch.input_shape and "path id: string" in patch.input_shape
    nest = eps["POST /v1/items"]
    assert nest.shape_source == "DTO class CreateItemDto"
    assert "CreateItemDto.qty (number), optional" in nest.input_shape
    assert eps["GET /api/orders/:id"].input_shape == "path id: string"


def test_walk_follows_route_controller_service_repo_in_call_order():
    express_only = [f for f in FILES if not f.startswith("app/")]   # no server action reaching the same service
    idx = _build(express_only)
    changed = {}
    for f in ("src/controllers/orders.controller.ts", "src/services/order.service.ts", "src/repos/order.repo.ts"):
        n = len(_read(f).splitlines())
        c, _ = assign_lines(idx.graph, f, range(1, n + 1))
        changed.update(c)
    plan = plan_walk(idx.graph, changed)
    lane = [s.title for s in plan.steps if s.entrypoint_id == "ep-post-api-orders"]
    assert lane == ["createOrder()", "OrderService.create()", "OrderService.checkItems()", "OrderRepo.insert()"]
    # the same reading order every run
    again = plan_walk(_build(express_only).graph, changed)
    assert [s.title for s in again.steps] == [s.title for s in plan.steps]


def test_find_symbol():
    idx = _build()
    assert [u.id for u in idx.find_symbol("OrderService.create")] == ["src/services/order.service.ts::OrderService.create"]
    assert [u.id for u in idx.find_symbol("createOrder()")] == ["src/controllers/orders.controller.ts::createOrder"]
    assert [u.id for u in idx.find_symbol("listUsers")] == ["legacy/users.js::listUsers"]


def test_large_repo_parses_only_files_that_matter(monkeypatch):
    monkeypatch.setattr(tsgraph, "SMALL_REPO", 0)
    idx = _build(changed=["src/repos/order.repo.ts"])
    parsed = set(idx.files)
    # importers up the chain (callers and entrypoints) are parsed; unrelated code is not
    assert {"src/repos/order.repo.ts", "src/services/order.service.ts", "src/services/index.ts",
            "src/controllers/orders.controller.ts", "src/routes/orders.ts", "src/app.ts",
            "app/actions.ts", "app/api/orders/[id]/route.ts"} <= parsed
    assert not any(p.startswith("legacy/") for p in parsed)
    # a file with a queue consumer is kept, with what it imports, so a published topic finds its handler
    assert {"src/nest/items.controller.ts", "src/nest/items.service.ts"} <= parsed
    assert "src/nest/main.ts" not in parsed
    labels = [e.label for e in idx.graph.entrypoints]
    assert "POST /api/orders" in labels and "GET /users" not in labels


def test_frameworks_chains_inline_handlers_and_consumers():
    files = {
        "a/express.ts": ("import { Router } from 'express';\nconst r = Router();\n"
                         "r.route('/books/:id').get(getBook).put(async (req, res) => { save(req.body); });\n"
                         "function getBook(req, res) { return load(req.params.id); }\n"
                         "function save(b) { return b; }\nfunction load(id) { return id; }\n"),
        "a/fastify.ts": ("import Fastify from 'fastify';\nconst fastify = Fastify();\n"
                         "fastify.route({ method: 'POST', url: '/pay', handler: pay });\n"
                         "async function pay(request, reply) { return 1; }\n"),
        "a/hono.ts": ("import { Hono } from 'hono';\nconst app = new Hono();\n"
                      "app.post('/notes', async (c) => c.json(await c.req.json()));\n"),
        "a/koa.ts": ("import Router from '@koa/router';\nconst router = new Router();\n"
                     "router.del('/x/:id', remove);\nfunction remove(ctx) { ctx.body = 1; }\n"),
        "a/events.ts": ("import { bus } from './bus';\nbus.subscribe('user.created', async (evt) => { welcome(evt); });\n"
                        "function welcome(e) { return e; }\n"
                        "export function pipe(stream) {\n  stream.on('data', (chunk) => { welcome(chunk); });\n}\n"),
        "a/client.ts": "import axios from 'axios';\nexport const api = axios.create();\nexport function f() { return api.get('/users', cfg); }\n",
    }
    idx = TsIndex.build(files.get, list(files))
    eps = {e.label: e for e in idx.graph.entrypoints}
    assert eps["GET /books/:id"].unit_id == "a/express.ts::getBook"
    assert eps["PUT /books/:id"].unit_id == "a/express.ts::PUT /books/:id"
    assert ("a/express.ts::save", "exact") in _targets(idx, "a/express.ts::PUT /books/:id")
    assert (eps["POST /pay"].unit_id, eps["POST /pay"].framework) == ("a/fastify.ts::pay", "fastify")
    assert eps["POST /notes"].framework == "hono"
    assert (eps["DEL /x/:id"].unit_id, eps["DEL /x/:id"].framework) == ("a/koa.ts::remove", "koa")
    sub = eps['on "user.created"']
    assert sub.kind == "consumer" and ("a/events.ts::welcome", "exact") in _targets(idx, sub.unit_id)
    # a stream handler inside a function stays part of that function, and an HTTP client is not a route
    assert ("a/events.ts::welcome", "exact") in _targets(idx, "a/events.ts::pipe")
    assert not any("/users" in label for label in eps)


def test_express_router_composition_gives_full_paths():
    files = {
        "src/main.ts": "import express from 'express';\nimport routes from './routes';\nconst app = express();\napp.use(routes);\n",
        "src/routes.ts": ("import { Router } from 'express';\nimport tags from './tags';\nimport users from './users';\n"
                          "const api = Router().use(tags).use('/people', users);\nexport default Router().use('/api', api);\n"),
        "src/tags.ts": ("import { Router } from 'express';\nconst router = Router();\n"
                        "router.get('/tags', async (req, res) => { res.json([]); });\nexport default router;\n"),
        "src/users.ts": ("const express = require('express');\nconst router = express.Router();\n"
                         "router.post('/', create);\nfunction create(req, res) { const { name, email } = req.body; }\n"
                         "module.exports = router;\n"),
    }
    idx = TsIndex.build(files.get, list(files))
    eps = {e.label: e for e in idx.graph.entrypoints}
    assert set(eps) == {"GET /api/tags", "POST /api/people"}
    # an inline handler is named by its full route, so the step title reads well
    assert idx.graph.units[eps["GET /api/tags"].unit_id].label == "GET /api/tags()"
    assert eps["POST /api/people"].unit_id == "src/users.ts::create"
    assert eps["POST /api/people"].shape_source == "inferred from the handler"
    assert '"name"' in eps["POST /api/people"].input_shape


def test_resolver_handles_jsonc_extensions_index_and_workspace_packages():
    assert strip_jsonc('{"a": "http://x", // c\n /* b */ "b": [1,],}') == '{"a": "http://x", \n  "b": [1]}'
    files = {
        "tsconfig.json": '{"compilerOptions": {"baseUrl": "src"}}',
        "src/lib/util.ts": "", "src/lib/index.ts": "", "src/main.ts": "",
        "packages/shared/package.json": '{"name": "@acme/shared", "main": "dist/index.js"}',
        "packages/shared/src/index.ts": "", "packages/shared/src/money.ts": "",
    }
    r = Resolver([f for f in files if f.endswith(".ts")], files.get, list(files))
    assert r.resolve("src/main.ts", "./lib/util.js") == "src/lib/util.ts"
    assert r.resolve("src/main.ts", "./lib") == "src/lib/index.ts"
    assert r.resolve("src/main.ts", "lib/util") == "src/lib/util.ts"
    assert r.resolve("src/main.ts", "@acme/shared") == "packages/shared/src/index.ts"
    assert r.resolve("src/main.ts", "@acme/shared/money") == "packages/shared/src/money.ts"
    assert r.resolve("src/main.ts", "react") is None


def test_regex_fallback_when_tree_sitter_cannot_load(no_tree_sitter):
    ok, why = tsgraph.tree_sitter_status()
    assert not ok and "tree_sitter" in why
    idx = _build()
    assert isinstance(idx, RegexTsIndex) and idx.parser == "regex" and "tree_sitter" in idx.fallback_reason
    labels = {e.label: e for e in idx.graph.entrypoints}
    assert labels["GET /users"].unit_id == "legacy/users.js::listUsers"
    assert "POST /items" in labels       # the regex rules know neither the global prefix nor always the method
    assert idx.find_symbol("createOrder")


def test_env_switch_forces_the_regex_fallback(monkeypatch):
    monkeypatch.setenv("PRTRAIL_TS_PARSER", "regex")
    idx = _build()
    assert idx.parser == "regex" and "PRTRAIL_TS_PARSER" in idx.fallback_reason


def _git_repo(tmp_path):
    repo = tmp_path / "shop"
    shutil.copytree(FIXTURE, repo)
    git = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)  # noqa: E731
    git("init", "-q", "-b", "main")
    git("-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    git("checkout", "-qb", "feature")
    repo_file = repo / "src/repos/order.repo.ts"
    repo_file.write_text(repo_file.read_text().replace(
        "    rows.push(order as Record<string, unknown>);\n",
        "    const row = { ...(order as Record<string, unknown>), createdAt: Date.now() };\n    rows.push(row);\n"))
    svc = repo / "src/services/order.service.ts"
    svc.write_text(svc.read_text().replace('throw new Error("empty order");', 'throw new Error("an order needs items");'))
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "Stamp orders with a creation time\n\n- orders get createdAt")
    return repo


@pytest.mark.parametrize("parser", ["tree-sitter", "regex"])
def test_pipeline_on_a_typescript_repo(tmp_path, monkeypatch, parser):
    from prtrail.emitter import ListEmitter
    from prtrail.engine.pipeline import initial_state, run_review
    from prtrail.engine.target import resolve_target
    from prtrail.models import ReviewState, reduce_events

    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PRTRAIL_FAKE_LLM", "1")
    if parser == "regex":
        tsgraph.reset_parser_cache()
        monkeypatch.setitem(sys.modules, "tree_sitter", None)
    repo = _git_repo(tmp_path)
    t = resolve_target("--local main..feature", cwd=str(repo))
    try:
        em = ListEmitter()
        run_review(t, em, fast=False, sleep=lambda s: None, seed=7)
        rs = ReviewState.model_validate(reduce_events(initial_state(t), em.events))
    finally:
        t.close()
        if parser == "regex":
            monkeypatch.delitem(sys.modules, "tree_sitter", raising=False)
            tsgraph.reset_parser_cache()
    assert rs.run.manifest["ts_parser"] == parser
    warned = [n.text for n in rs.narration if "tree-sitter" in n.text]
    if parser == "regex":
        assert warned and "did not load" in warned[0]
        return
    assert not warned
    # both entrypoints that reach the changed code, and nothing that does not
    assert [e.label for e in rs.entrypoints] == ["POST server action placeOrder", "POST /api/orders"]
    assert rs.entrypoints[1].shape_source == "zod schema CreateOrderSchema"
    assert [(s.title, s.entrypoint_id) for s in rs.steps] == [
        ("OrderService.checkItems()", "ep-post-server-action-placeorder"),
        ("OrderRepo.insert()", "ep-post-server-action-placeorder")]
    assert rs.coverage.logic_lines_done == rs.coverage.logic_lines_total

"""Python and TypeScript indexes, entrypoint rule packs, input shapes and the call-order walk."""

from prtrail.engine.diff import load_diff
from prtrail.engine.fake import make_sample_repo
from prtrail.engine.gitutil import CodeSource
from prtrail.engine.graph import assign_lines, plan_walk
from prtrail.engine.pygraph import PyIndex
from prtrail.engine.tsgraph import TsIndex


def _index(files: dict) -> PyIndex:
    return PyIndex.build(files.get, list(files))


def _sample(tmp_path):
    repo = str(tmp_path / "repo")
    base, head = make_sample_repo(repo)
    src = CodeSource(repo_path=repo, sha=head)
    idx = PyIndex.build(src.read, [f for f in src.files() if f.endswith(".py")])
    diffs = {d.path: d for d in load_diff(repo, base, head)}
    return repo, base, head, src, idx, diffs


def test_fastapi_entrypoint_prefix_and_input_shape(tmp_path):
    _, _, _, _, idx, _ = _sample(tmp_path)
    eps = {e.label: e for e in idx.graph.entrypoints}
    assert "POST /v1/documents" in eps, eps.keys()
    ep = eps["POST /v1/documents"]
    assert ep.kind == "http_route" and ep.framework == "fastapi"
    assert ep.shape_source == "pydantic model DocumentIn"
    assert '"filename"' in ep.input_shape and 'default "normal"' not in ep.input_shape
    assert "DocumentIn.priority (str), default 'normal'" in ep.input_shape
    assert "db" not in ep.input_shape  # Depends(...) parameters are not part of the body
    consumer = [e for e in idx.graph.entrypoints if e.kind == "consumer"]
    assert consumer and consumer[0].topic == "job.created"


def test_call_resolution_confidence_and_topics(tmp_path):
    _, _, _, _, idx, _ = _sample(tmp_path)
    route = idx.graph.units["app/routes/documents.py::create_document"]
    assert ("app/services/jobs.py::create_job", "exact") in [t for c in route.calls for t in c.targets]
    job = idx.graph.units["app/services/jobs.py::create_job"]
    pub = [c for c in job.calls if c.kind == "publish"]
    assert pub and pub[0].topic == "job.created"
    tx = [t for c in job.calls if c.name == "db.transaction" for t in c.targets]
    assert tx == [("app/db.py::DB.transaction", "likely")]
    handle = idx.graph.units["app/workers/extract.py::ExtractionWorker.handle"]
    assert ("app/workers/extract.py::ExtractionWorker.extract", "likely") in [t for c in handle.calls for t in c.targets]


def test_walk_follows_call_order_through_queue_and_lists_leftovers(tmp_path):
    _, _, _, src, idx, diffs = _sample(tmp_path)
    changed, loose = {}, {}
    for path, d in diffs.items():
        if path.endswith(".py") and not path.startswith("tests/"):
            c, l = assign_lines(idx.graph, path, d.changed_head_lines())
            changed.update(c)
            if l:
                loose[path] = l
    plan = plan_walk(idx.graph, changed, loose_lines=loose)
    titles = [s.title for s in plan.steps]
    lane = [s.title for s in plan.steps if s.entrypoint_id == "ep-post-v1-documents"]
    assert lane[:2] == ["create_document()", "create_job()"]
    assert lane.index("create_job()") < lane.index("ExtractionWorker.handle()") < lane.index("ExtractionWorker.extract()")
    # the orphan function is reviewed in the leftover pass
    left = [s for s in plan.steps if s.entrypoint_id is None]
    assert any(s.title == "orphan()" and s.reason == "leftover" for s in left)
    assert "app/unused.py::orphan" in plan.unreached_units
    # queue topic: publish -> data node -> consumer, with the delivery edge inferred
    topic = [n for n in plan.nodes if n.kind == "data"]
    assert topic and topic[0].label == 'queue "job.created"'
    inferred = [e for e in plan.edges if e.inferred]
    assert any(e.source == topic[0].id for e in inferred)
    # the import line in jobs.py is reviewed with create_job, not as its own step
    job_step = next(s for s in plan.steps if s.title == "create_job()")
    assert 2 in job_step.highlight_lines and job_step.start == 2
    # context: the unchanged publish() is pulled in as context for create_job
    assert "app/events.py::publish" in job_step.context_unit_ids
    assert len(titles) == len(set(s.id for s in plan.steps))


def test_flask_django_celery_click_rules():
    files = {
        "web/app.py": ("from flask import Flask, Blueprint\napp = Flask(__name__)\nbp = Blueprint('b', __name__, url_prefix='/api')\n\n"
                       "@bp.route('/items', methods=['POST'])\ndef add_item():\n    return 'ok'\n\n"
                       "@app.get('/health')\ndef health():\n    return 'ok'\n"),
        "shop/views.py": "def order_view(request):\n    return None\n\nclass ItemView(View):\n    def post(self, request):\n        return None\n",
        "shop/urls.py": "from django.urls import path\nfrom shop import views\nurlpatterns = [path('orders/', views.order_view), path('items/', views.ItemView.as_view())]\n",
        "tasks.py": "from celery import shared_task\n\n@shared_task\ndef send_mail(to):\n    pass\n",
        "cli.py": "import click\n\n@click.command()\ndef sync():\n    pass\n",
    }
    labels = {e.label: e for e in _index(files).graph.entrypoints}
    assert "POST /api/items" in labels and labels["POST /api/items"].framework == "flask"
    assert "GET /health" in labels
    assert "ROUTE /orders/" in labels and labels["ROUTE /orders/"].framework == "django"
    assert "POST /items/" in labels
    assert labels["task send_mail"].kind == "job"
    assert labels["command sync"].kind == "cli"


def test_typescript_express_and_nest_routes():
    files = {
        "src/routes.ts": ("import { createOrder } from './orders';\nconst router = Router();\n"
                          "router.post('/orders', auth, createOrder);\n"),
        "src/orders.ts": "export async function createOrder(req, res) {\n  const o = save(req.body);\n  res.json(o);\n}\n\nfunction save(b) {\n  return b;\n}\n",
        "src/items.controller.ts": ("@Controller('items')\nexport class ItemsController {\n  @Post()\n  create(dto: CreateItem) {\n"
                                    "    return this.store(dto);\n  }\n\n  store(dto: CreateItem) {\n    return dto;\n  }\n}\n"),
    }
    idx = TsIndex.build(files.get, list(files))
    labels = {e.label: e for e in idx.graph.entrypoints}
    assert labels["POST /orders"].unit_id == "src/orders.ts::createOrder"
    assert labels["POST /items"].unit_id == "src/items.controller.ts::ItemsController.create"
    create = idx.graph.units["src/orders.ts::createOrder"]
    assert ("src/orders.ts::save", "exact") in [t for c in create.calls for t in c.targets]
    ctl = idx.graph.units["src/items.controller.ts::ItemsController.create"]
    assert ("src/items.controller.ts::ItemsController.store", "likely") in [t for c in ctl.calls for t in c.targets]


def test_acme_fixture_walks_post_documents_into_jobs_and_worker():
    import os
    import subprocess
    import sys
    from pathlib import Path
    import pytest

    path = "/tmp/acme-docs-api"
    maker = Path(__file__).resolve().parents[1] / "examples" / "make_acme_repo.py"
    if not os.path.isdir(path):
        if not maker.exists():
            pytest.skip("acme fixture generator not present")
        subprocess.run([sys.executable, str(maker), path], check=True, capture_output=True)
    from prtrail.engine.gitutil import run_git
    base = run_git(["rev-parse", "main"], path).strip()
    head = run_git(["rev-parse", "feature/async-extraction"], path).strip()
    src = CodeSource(repo_path=path, sha=head)
    idx = PyIndex.build(src.read, [f for f in src.files() if f.endswith(".py")])
    labels = [e.label for e in idx.graph.entrypoints]
    assert "POST /documents" in labels
    changed = {}
    for d in load_diff(path, base, head):
        if d.path.endswith(".py") and not d.path.startswith(("tests/", "api_client/")) and d.change != "deleted":
            c, _ = assign_lines(idx.graph, d.path, d.changed_head_lines())
            changed.update(c)
    plan = plan_walk(idx.graph, changed)
    lane_files = [s.file for s in plan.steps if s.entrypoint_id == "ep-post-documents"]
    assert "services/jobs.py" in lane_files and "workers/extract.py" in lane_files
    assert lane_files.index("services/jobs.py") < lane_files.index("workers/extract.py")


def test_files_without_a_graph_become_hunk_steps():
    from prtrail.engine.graph import CodeGraph
    plan = plan_walk(CodeGraph(), {}, ungraphed_files={"svc/main.go": [10, 11, 12, 80]})
    assert [s.title for s in plan.steps] == ["svc/main.go lines 10 to 12", "svc/main.go line 80"]
    assert all(s.reason == "file" and s.entrypoint_id is None for s in plan.steps)
    assert plan.steps[0].start == 5 and plan.steps[0].end == 17

from xgpu.scheduling.placement import Candidate, eligible, place_group
from xgpu.workloads.base import Requirements

GPU = Requirements(gpu=True)


def node(
    server_id,
    owner=1,
    *,
    site="a",
    shared=False,
    free=1,
    active=0,
    vram=8_000,
    caps=("w",),
    groups=False,
    address="10.0.0.1",
):
    return Candidate(
        server_id=server_id,
        owner_id=owner,
        site=site,
        is_shared=shared,
        capabilities=frozenset(caps),
        free_slots=free,
        active=active,
        gpu_memory_mb=vram,
        in_user_groups=groups,
        address=address,
    )


def test_filters_access_slots_capabilities_and_gpu():
    kwargs = {"user_id": 1, "workload": "w", "req": GPU}
    assert eligible(node(1), **kwargs)
    assert not eligible(node(1, owner=2), **kwargs)  # private node of someone else
    assert eligible(node(1, owner=2, shared=True), **kwargs)
    assert eligible(node(1, owner=2, groups=True), **kwargs)
    assert not eligible(node(1, free=0), **kwargs)
    assert not eligible(node(1, caps=("other",)), **kwargs)
    assert not eligible(node(1, vram=0), **kwargs)
    assert not eligible(node(1, vram=4_000), user_id=1, workload="w", req=Requirements(min_gpu_memory_mb=8_000))
    assert eligible(node(1, vram=0), user_id=1, workload="w", req=Requirements(gpu=False))


def test_prefers_own_node_then_less_load_then_more_vram():
    own = node(1, owner=1, vram=4_000)
    shared_big = node(2, owner=2, shared=True, vram=48_000)
    assert place_group([shared_big, own], size=1, user_id=1, workload="w", req=GPU) == [own]

    busy = node(3, free=2, active=1, vram=8_000)
    idle = node(4, free=1, active=0, vram=8_000)
    assert place_group([busy, idle], size=1, user_id=1, workload="w", req=GPU) == [idle]


def test_gang_is_all_or_nothing_on_one_site():
    nodes = [node(1, site="a"), node(2, site="b"), node(3, site="b", free=0)]
    assert place_group(nodes, size=2, user_id=1, workload="w", req=GPU) is None

    nodes.append(node(4, site="b"))
    chosen = place_group(nodes, size=2, user_id=1, workload="w", req=GPU)
    assert chosen is not None
    assert {c.server_id for c in chosen} == {2, 4}
    assert {c.site for c in chosen} == {"b"}


def test_no_candidates():
    assert place_group([], size=1, user_id=1, workload="w", req=GPU) is None


def test_gang_members_need_an_address_the_others_reach():
    nodes = [node(1), node(2, address=None)]
    assert place_group(nodes, size=2, user_id=1, workload="w", req=GPU) is None
    assert place_group(nodes, size=1, user_id=1, workload="w", req=GPU) is not None  # one node needs none
    nodes.append(node(3, address="10.0.0.3"))
    assert {c.server_id for c in place_group(nodes, size=2, user_id=1, workload="w", req=GPU)} == {1, 3}

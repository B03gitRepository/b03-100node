"""在 RC 当前快照上预求候选技能。每项沿用原权限和逐步容量守卫，物理写入前由 OM 重新读取。"""
from official_choice_wire import digest, observed_symbol
from official_roles import executable_step


VERSION = "fresh-qos-first-step.v1"
FRESH_US = 30_000_000


def prior_quality(record, as_of):
    mark = observed_symbol(record, as_of, FRESH_US)
    if mark == "~" and record.get("status") == "running" and type(record.get("qosMeet")) is bool:
        return "~+" if record["qosMeet"] else "~-"
    return mark


def inspect_plans(envelope, legal, rules, plans):
    payload = envelope["payload"]
    snapshot, diagnosis = payload["snapshot"], payload["diagnosis"]
    grants = set(diagnosis["authority"]["executableServiceIds"])
    facts = diagnosis["selectionEvidence"]
    evidence = {}
    for symbol in legal:
        if symbol == "A":
            continue
        proposal = rules[symbol]._choose(envelope)
        changed = proposal["audit"]["changedServiceIds"]
        if not proposal["audit"]["valid"] or not set(changed) <= grants:
            raise ValueError("候选方案超出工单权限或未通过原规则核验")
        plans[symbol] = proposal
        usable = []
        healthy = []
        for service in sorted(changed, key=lambda sid: (-snapshot["requests"][sid]["priority"], sid)):
            target = proposal["target"][service]
            ok, guard = executable_step(snapshot, diagnosis, service, target)
            if not ok:
                continue
            quality = prior_quality(facts["services"].get(service), facts["asOfUs"])
            if quality == "+":
                healthy.append(service)
                continue
            usable.append({"service": service, "pathSha256": digest(target["linkIds"]),
                           "observedQos": quality, "predictedSatisfied": guard.get("predictedSatisfied")})
        evidence[symbol] = {"targetSha256": digest(proposal["target"]), "eligibleSteps": len(usable),
                            "first": usable[0] if usable else None, "recentHealthy": healthy}
    return {"version": VERSION, "structuralLegal": list(legal), "proposals": evidence}

"""在冻结动作目录下区分无需下发、单一合法动作、已确认的简单首装与有取舍的模型选策。"""
from official_roles import OfficialRoles, executable_step
from official_choice_menu import menu
from official_choice_wire import InputOutsideProfile, accept, digest, fallback, prepare


def simple_install(snapshot, diagnosis, available, delivered, as_of):
    ids=diagnosis["authority"]["executableServiceIds"]
    if "C" not in available or len(ids)!=1:
        return None
    sid=ids[0]
    if snapshot["assignments"].get(sid) or diagnosis["capacityU"]["services"][sid]["class"]!="has_single_bandwidth_path":
        return None
    record=delivered.get(sid,{})
    if (record.get("status")!="pending" or type(record.get("sampleUs")) is not int
        or type(record.get("receivedUs")) is not int or record["receivedUs"]>as_of
        or not 0<=as_of-record["sampleUs"]<=30_000_000):
        return None
    if any(diagnosis["evidence"]["occupied"].get(k,0)>v["params"]["bandwidthBps"] for k,v in snapshot["links"].items()):
        return None
    role=OfficialRoles("C",skills="diagnose")
    order={"kind":"control_request","snapshot_id":snapshot["stateVersion"],"payload":{"snapshot":snapshot,"diagnosis":diagnosis}}
    plan=role.handle(order)
    if not plan["audit"]["valid"] or plan["audit"]["changedServiceIds"]!=[sid]:
        return None
    target=plan["target"][sid]
    ok,evidence=executable_step(snapshot,diagnosis,sid,target)
    if not ok or evidence.get("predictedSatisfied") is not True:
        return None
    return {"service":sid,"targetDigest":digest(target),"basis":"sole_pending_first_install_meets_original_qos"}


def display_reply(reply):
    choice=reply.get("choices")
    first=choice[0] if isinstance(choice,list) and len(choice)==1 else {}
    message=first.get("message") if isinstance(first,dict) else None
    content=message.get("content") if isinstance(message,dict) else None
    usage=reply.get("usage")
    return {"id":reply.get("id"),"model":reply.get("model"),
            "choices":[{"message":{"content":content}}] if isinstance(content,str) and len(content)<=8 else [],
            "usage":{key:usage.get(key) for key in ("prompt_tokens","completion_tokens")} if isinstance(usage,dict) else {}}


def decide(snapshot,diagnosis,enabled,delivered,as_of,tokenizer,alias,fallback_order,send,*,screen=None,include_hints=False):
    active=menu(snapshot,diagnosis,enabled)
    legal=active["legal"]
    base={"state":snapshot["stateVersion"],"menuPruning":active,"modelAttempted":False,
          "modelResponseReceived":False,"validModelSelection":False}
    mode=active["method"]
    if mode=="no_authorized_changes":
        return {**base,"selected":None,"method":mode}
    if mode=="deterministic_pruned":
        return {**base,"selected":legal[0],"method":mode}
    repair=simple_install(snapshot,diagnosis,legal,delivered,as_of)
    if repair:
        return {**base,"selected":"C","method":"deterministic_simple_install","evidence":repair}
    hints = None
    if screen is not None:
        audit = screen(legal)
        base["proposalScreen"] = audit
        rows = audit["proposals"]
        rejected = {symbol: "no_executable_first_step_on_delivered_evidence" for symbol in rows if not rows[symbol]["first"]}
        legal = [symbol for symbol in legal if symbol not in rejected]
        active = {**active, "legal": legal, "removed": {**active["removed"], **rejected},
                  "method": "model_candidate" if len(legal) > 1 else "deterministic_pruned"}
        base["menuPruning"] = active
        if active["method"] == "deterministic_pruned":
            return {**base, "selected": legal[0], "method": active["method"]}
        if include_hints:
            hints = {symbol: rows[symbol]["first"] for symbol in legal if symbol in rows}
    try:
        trace,body=prepare(snapshot,diagnosis,enabled,delivered,as_of,tokenizer,alias,selection=active,hints=hints)
    except InputOutsideProfile as exc:
        return {**base, "method":"fallback_input_outside_profile", "inputTokens":exc.tokens,
                "selected":fallback(legal,fallback_order)}
    base.update(modelAttempted=True,input=trace)
    try:
        raw=send(body)
    except (OSError,TimeoutError):
        return {**base,"selected":fallback(legal,fallback_order),"method":"fallback_transport_error"}
    base["modelResponseReceived"]=True
    if not isinstance(raw,dict):
        return {**base,"method":"fallback_invalid_response","reply":None,"selected":fallback(legal,fallback_order)}
    reply=display_reply(raw)
    try:
        choice=accept(body,trace,reply)
    except (ValueError,KeyError,TypeError,IndexError):
        return {**base,"method":"fallback_invalid_response","reply":reply,"selected":fallback(legal,fallback_order)}
    return {**base,"method":"gateway","selected":choice["selected"],"wire":choice["wire"],"validModelSelection":True,"reply":reply}


def replay(receipt,snapshot,diagnosis,enabled,delivered,as_of,tokenizer,alias,fallback_order):
    """凭原生工单、冻结分词器和精简的原生网关回执离线重算；官方联调另核调用序号和实际下发。"""
    def saved_response(_):
        if receipt["method"]=="fallback_transport_error":
            raise TimeoutError()
        return receipt.get("reply")
    expected=decide(snapshot,diagnosis,enabled,delivered,as_of,tokenizer,alias,fallback_order,saved_response)
    if receipt!=expected:
        raise ValueError("选策无法从同一状态、原权限、冻结模型与合法掩码重建")
    return True

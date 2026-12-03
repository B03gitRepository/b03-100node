"""按当前授权与已送达 QoS 读回生成单字符选策请求，校验原生模型返回的身份、掩码与 token 用量。"""
import hashlib
import json

from official_choice_menu import TOOLS, chat_text, expanded_state, menu, messages, wire_map


def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()


def observed_symbol(item, as_of, max_age):
    if item is None:
        return "?"
    sampled,received=item["sampleUs"],item["receivedUs"]
    if type(sampled) is not int or type(received) is not int or sampled>as_of or received>as_of:
        raise ValueError("业务读回尚未送达本次决策")
    if as_of-sampled>max_age:
        return "~"
    if item.get("status")!="running" or type(item.get("qosMeet")) is not bool:
        return "?"
    return "+" if item["qosMeet"] else "-"


class InputOutsideProfile(ValueError):
    def __init__(self, tokens):
        self.tokens = tokens
        super().__init__(f"该工单完整输入为 {tokens} token，超出当前模型配置的实测范围")


def prepare(snapshot,diagnosis,enabled,measured,as_of,tokenizer,alias,*,selection=None,hints=None):
    if type(as_of) is not int:
        raise ValueError("缺少已送达业务证据的决策时刻")
    if selection is None:
        selection=menu(snapshot,diagnosis,enabled)
    if selection["method"]!="model_candidate":
        return selection,None
    prompt=messages(snapshot,diagnosis,selection)
    state=json.loads(prompt[1]["content"])
    records=expanded_state(state)["services"]
    official="".join(observed_symbol(measured.get(s[0]),as_of,30_000_000) for s in records)
    state["actualQos"]=official
    prompt[1]["content"]=json.dumps(state,ensure_ascii=False,separators=(",",":"),allow_nan=False)
    prompt[0]["content"]+=("actualQos 按业务行排列。+ 和 - 分别为最近30秒内已送达的官方保障达标和失保，"
                           "~ 表示过期，? 表示未知。表中健康列为按配置核算的结果。")
    symbols=wire_map(tokenizer,enabled)
    bias={str(symbols[k]):100 for k in selection["legal"]}
    total=len(tokenizer.encode(chat_text(prompt),add_special_tokens=False).ids)
    hint_status = None
    if hints:
        positions = {record[0]: i for i, record in enumerate(records)}
        state["firstSteps"] = [[TOOLS[k][0], positions[v["service"]], v["observedQos"]] for k,v in hints.items()]
        extra = "firstSteps 每行给出工具字符、首个候选业务的零起始行号和实测状态。~+、~- 是已过期的上次达标或失保，下发前会重查。"
        richer = [{"role":"system","content":prompt[0]["content"] + extra},
                  {"role":"user","content":json.dumps(state,ensure_ascii=False,separators=(",",":"),allow_nan=False)}]
        richer_count = len(tokenizer.encode(chat_text(richer),add_special_tokens=False).ids)
        if 500 <= richer_count <= 1500:
            prompt, total, hint_status = richer, richer_count, "included"
        else:
            hint_status = "optional_first_steps_outside_token_profile"
    if not 500<=total<=1500:
        raise InputOutsideProfile(total)
    body={"model":alias,"messages":prompt,"temperature":0,"max_tokens":1,"logit_bias":bias,"stream":False}
    trace={"menuPruning":selection,"symbolTokens":{k:symbols[k] for k in selection["legal"]},
           "inputSha256":digest(prompt),"requestSha256":digest(body),"promptTokens":total,"actualQos":official}
    if hint_status is not None:
        trace["firstStepHints"] = hint_status
    return trace,body


def accept(body,trace,reply):
    choices=reply.get("choices")
    if not isinstance(choices,list) or len(choices)!=1:
        raise ValueError("网关须返回一个候选输出")
    choice=choices[0]["message"]["content"]
    legal=trace["menuPruning"]["legal"]
    from_wire={TOOLS[k][0]:k for k in legal}
    usage=reply["usage"]
    if (digest(body)!=trace["requestSha256"] or digest(body["messages"])!=trace["inputSha256"]
        or body["logit_bias"]!={str(trace["symbolTokens"][k]):100 for k in legal}
        or set(trace["symbolTokens"])!=set(legal) or len(legal)!=len(from_wire) or choice not in from_wire
        or reply.get("model")!=body["model"] or not isinstance(reply.get("id"),str) or not reply["id"]
        or type(usage.get("completion_tokens")) is not int or usage["completion_tokens"]!=1
        or type(usage.get("prompt_tokens")) is not int or usage["prompt_tokens"]!=trace["promptTokens"]):
        raise ValueError("网关返回的模型、动作、合法掩码或输入输出计数不符")
    return {"selected":from_wire[choice],"wire":choice,"completionId":reply["id"],"model":reply["model"],
            "promptTokens":usage["prompt_tokens"],"completionTokens":usage["completion_tokens"],
            "cachedTokens":usage.get("prompt_tokens_details",{}).get("cached_tokens")}


def fallback(legal,ordered):
    for skill in ordered:
        if skill in legal:
            return skill
    raise ValueError("回退目录与本单合法动作无交集")

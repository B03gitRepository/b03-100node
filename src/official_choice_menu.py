"""从 OM 工单生成合法动作、原带宽和五项 QoS 的无损紧凑表示。"""
import json
from decimal import Decimal

from b03.solver import usable
from official_path_search import reachable, threshold_graph

TOOLS = {
    "A": ("A", "hold_current", "保持当前配置，避免无收益的切换。"),
    "C": ("C", "bounded_search", "快速有界搜路，适合有单路余量、需要及时恢复的业务。"),
    "I": ("I", "pair_repack", "联合重排相互竞争的业务，并按保留其他已占资源的条件核准每一步。"),
    "T": ("T", "cache_recovery_t", "复核已记忆的健康备路，备路失效时按原预算补搜完整单路。"),
    "R1": ("1", "retained-relief", "允许保留拥塞共用边，优先降低所有链路名义超载之和。"),
    "R2": ("2", "peak-relief", "寻找能降低最严重单链路超载的配置，同时保持其他业务占用。"),
}
QOS=("bandwidthBps","delayMs","jitterMs","ber","packetLossRate")
IMPOSSIBLE_WITH_OTHERS_FIXED={"cut_below_demand","split_only","endpoint_unavailable"}


def menu(snapshot, diagnosis, enabled):
    if not enabled or enabled[0]!="A" or len(enabled)!=len(set(enabled)) or set(enabled)-TOOLS.keys():
        raise ValueError("动作目录缺少保持动作、存在重复或有不支持的项")
    ids=diagnosis["authority"]["executableServiceIds"]
    if not ids:
        return {"legal":[],"method":"no_authorized_changes","physicalBlocked":[],"removed":{}}
    capacity=diagnosis["capacityU"]
    if capacity["state"]!=snapshot["stateVersion"] or set(capacity["services"])!=set(ids):
        raise ValueError("容量诊断与本次授权范围不匹配")
    loads=diagnosis["evidence"]["occupied"]
    excess=any(loads.get(k,0)>v["params"]["bandwidthBps"] for k,v in snapshot["links"].items())
    removed={}
    if not excess:
        for tool in ("R1","R2"):
            if tool in enabled:removed[tool]="no_nominal_overload"
    cert=capacity["services"]
    blocked=[]
    if all(cert[s]["class"] in IMPOSSIBLE_WITH_OTHERS_FIXED for s in ids):
        if "T" in enabled:removed["T"]="no_admissible_full_bandwidth_route_with_other_reservations_held"
        raw={key:(v["srcNodeId"],v["dstNodeId"],v["params"]["bandwidthBps"]) for key,v in snapshot["links"].items()
             if usable(snapshot["nodes"],v)}
        graphs={}
        for sid in ids:
            req=snapshot["requests"][sid]
            a,b=req["srcNodeId"],req["dstNodeId"]
            amount=req["requirement"]["bandwidthBps"]
            if amount not in graphs:
                graphs[amount]=threshold_graph(raw,amount,1e-9)
            if a!=b and b not in reachable(graphs[amount],a):
                blocked.append(sid)
        if len(blocked)==len(ids) and not excess:
            for tool in ("C","I"):
                if tool in enabled:removed[tool]="no_physical_unsplit_route_even_with_all_reservations_released"
    legal=[tool for tool in enabled if tool not in removed]
    return {"legal":legal,"method":"deterministic_pruned" if len(legal)==1 else "model_candidate",
            "removed":removed,"physicalBlocked":sorted(blocked)}


INSTRUCTION = (
    "你在通信网络工单中担任资源控制 RC，只从本单菜单选一个工具，回复该工具括号内的单个字符。"
    "OM 已交付节点、业务和链路观测。求解器随后生成配置并再次核对权限、完整需求和容量，设备将确认执行。"
    "目标是让更多已授权的测试业务以原速率满足原 QoS，并兼顾业务优先级与视频、语音切路中断。"
    "遇到改善很小、证据陈旧或切换会损害已保障业务时，可以保持。实际用户保障依赖流量观测，名义余量只作选策依据。"
    "业务表各列依次为业务、源节点、目的节点、类别、优先级、需求编号、当前路径跳数、已配置状态、保留其他业务后的容量诊断和知识依据。"
    "需求表每行四项质量上限与原带宽按 [bit/s, 毫秒时延, 毫秒抖动, 比特误码率, 丢包率] 排列。"
    "容量诊断里的 has_single_bandwidth_path 表示有满足带宽的单路，仍需核查质量；split_only 表示汇总割容量够、单路不足；"
    "cut_below_demand 表示保留别人当前占用后割容量不足；endpoint_unavailable 代表端点离线。"
    "现有路径上同时承载的其他业务继续占用资源。即使单业务走不通，联合重排有时仍有空间。"
    "过载表给出链路数、总超出容量和最高单链路超出容量，单位 bit/s。菜单已按本单证据和权限裁剪。"
)


def numbered_ids(values):
    import re
    from os.path import commonprefix
    prefix=commonprefix(values)
    prefix=prefix.rstrip("0123456789")
    tail=[v[len(prefix):] for v in values]
    if tail and len({len(v) for v in tail})==1 and all(re.fullmatch(r"[0-9]+",v) for v in tail):
        return [prefix,len(tail[0])], [int(v) for v in tail]
    names=list(dict.fromkeys(values))
    return names, [names.index(v) for v in values]


def dense_state(state):
    rows=state["services"]
    sid_book,sid_values=numbered_ids([r[0] for r in rows])
    nodes=[x for r in rows for x in (r[1],r[2])]
    node_book,node_values=numbered_ids(nodes)
    vocab={key:[] for key in ("type","health","capacity","knowledge")}
    def index(k,v):
        if v not in vocab[k]:
            vocab[k].append(v)
        return vocab[k].index(v)
    values=state["requirements"]
    # 仅在整列能精确表示时变更单位；解码后的五项数值逐业务与原快照比对。
    def exact(v):
        x=Decimal(str(v))
        return int(x) if x==x.to_integral_value() else float(x)
    def integral_at(column,factor):
        return all(Decimal(str(q[column]))*factor==(Decimal(str(q[column]))*factor).to_integral_value() for q in values)
    rate_unit=1000 if integral_at(0,Decimal("0.001")) else 1
    ber_scale=1000000 if integral_at(3,1000000) else 1
    loss_scale=100 if integral_at(4,100) else 1
    requirements=[[exact(Decimal(str(q[0]))/rate_unit),exact(q[1]),exact(q[2]),
                   exact(Decimal(str(q[3]))*ber_scale),exact(Decimal(str(q[4]))*loss_scale)] for q in values]
    packed=[]
    for i,r in enumerate(rows):
        token_row=[sid_values[i],node_values[2*i],node_values[2*i+1],index("type",r[3]),r[4],r[5],r[6],
                   index("health",r[7]),index("capacity",r[8]),index("knowledge",r[9])]
        packed.append(" ".join(str(x) for x in token_row))
    return {**state,"encoding":"indexed-v2","idBooks":[sid_book,node_book],"vocabulary":vocab,
            "units":["kbps" if rate_unit==1000 else "bps","ms","ms","ppm" if ber_scale==1000000 else "ratio",
                     "percent" if loss_scale==100 else "ratio"], "requirements":requirements,"services":packed}


def expanded_state(state):
    if state.get("encoding")!="indexed-v2":
        return state
    def decode(book,number):
        if len(book)==2 and type(book[1]) is int:
            return book[0]+str(number).zfill(book[1])
        return book[number]
    a,b=state["idBooks"];v=state["vocabulary"]
    unpacked=[]
    for text in state["services"]:
        s,x,y,t,p,r,h,c,u,k=map(int,text.split())
        unpacked.append([decode(a,s),decode(b,x),decode(b,y),v["type"][t],p,r,h,v["health"][c],v["capacity"][u],v["knowledge"][k]])
    units=state["units"]
    def restored(value,factor):
        v=Decimal(str(value))*Decimal(str(factor))
        return int(v) if v==v.to_integral_value() else float(v)
    full=[[restored(q[0],1000 if units[0]=="kbps" else 1),q[1],q[2],
           restored(q[3],0.000001 if units[3]=="ppm" else 1),restored(q[4],0.01 if units[4]=="percent" else 1)]
          for q in state["requirements"]]
    future={k:x for k,x in state.items() if k not in ("idBooks","vocabulary","units","encoding")}
    return {**future,"requirements":full,"services":unpacked}


def messages(snapshot,diagnosis,decision):
    ids=sorted(diagnosis["authority"]["executableServiceIds"],
               key=lambda k:(-snapshot["requests"][k]["priority"],k))
    if decision["method"]!="model_candidate":
        raise ValueError("确定性短路无需模型输入")
    knowledge=diagnosis.get("technicalKnowledge")
    if knowledge is not None and knowledge["snapshot"]!=snapshot["stateVersion"]:
        raise ValueError("知识查询未绑定当前状态")
    refs=knowledge["byService"] if knowledge else {}
    cert=diagnosis["capacityU"]["services"]
    loads=diagnosis["evidence"]["occupied"]
    ordered=sorted((v-snapshot["links"][k]["params"]["bandwidthBps"],k) for k,v in loads.items() if v>snapshot["links"][k]["params"]["bandwidthBps"])
    profiles=[]
    rows=[]
    for sid in ids:
        req=snapshot["requests"][sid]
        quality=[req["requirement"][field] for field in QOS]
        if quality not in profiles:
            profiles.append(quality)
        assigned=snapshot["assignments"].get(sid)
        fact=refs.get(sid,{})
        hits=[v["id"] for v in fact.get("references",[])]
        rows.append([sid,req["srcNodeId"],req["dstNodeId"],req["serviceType"],req["priority"],
                     profiles.index(quality),len(assigned["linkIds"]) if assigned else 0,
                     diagnosis["evidence"]["health"][sid],cert[sid]["class"],[fact.get("status"),hits] if fact else None])
    state={"trigger":diagnosis["trigger"].get("kind"),"nodes":len(snapshot["nodes"]),"links":len(snapshot["links"]),
           "totalServices":len(snapshot["requests"]),"authorized":len(ids),"otherServicesRetained":len(snapshot["requests"])-len(ids),
           "unavailableNodes":sum(not v["_online"] for v in snapshot["nodes"].values()),
           "unavailableLinks":sum(not v["_online"] for v in snapshot["links"].values()),
           "overload":[len(ordered),sum(v for v,k in ordered),ordered[-1][0] if ordered else 0],
           "requirements":profiles,"services":rows,"knowledgeReferences":sorted(knowledge["references"]) if knowledge else [],
           "tools":[[k,TOOLS[k][0],TOOLS[k][1],TOOLS[k][2]] for k in decision["legal"]]}
    prompt=INSTRUCTION
    if len(rows)>=8:
        packed=dense_state(state)
        if expanded_state(packed)!=state:
            raise ValueError("紧凑表示未能完整还原业务证据")
        state=packed
        prompt=("你是资源控制 RC。用已送达的工单状态选择一个合法工具，只输出 tools 中该工具第二列的一个字符。"
                "优先保障原需求，兼顾优先级和高优音视频切换中断。其他业务占用仍然有效，容量诊断以保留这些占用为条件。单路带宽足够时仍须核验全部 QoS。"
                "services 每行依次为业务、源、目的、类型、优先级、需求号、路径跳数、健康、容量和知识。"
                "idBooks 为业务和节点的前缀与数字宽度或名称表；类型、健康、容量和知识从各自词表按零起始编号取值。"
                "requirements 逐行给出原带宽、时延、抖动、误码率和丢包率，单位见 units。overload 为超载链路数、总超出量、最大单边超出量，后两项为 bit/s。")
    return [{"role":"system","content":prompt},{"role":"user","content":json.dumps(state,ensure_ascii=False,separators=(",",":"))}]


def chat_text(turns):
    return "".join("<|im_start|>"+m["role"]+"\n"+m["content"]+"<|im_end|>\n" for m in turns)+"<|im_start|>assistant\n"


def wire_map(tokenizer,enabled):
    result={}
    for key in enabled:
        wire=TOOLS[key][0]
        ids=tokenizer.encode(wire,add_special_tokens=False).ids
        if len(ids)!=1 or tokenizer.decode(ids)!=wire or ids[0] in result.values():
            raise ValueError("输出符号无法唯一编码为一个 token")
        result[key]=ids[0]
    return result

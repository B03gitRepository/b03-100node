"""从授权原生归档显式采集、冻结、查询和导出经验。正常运行工单只读指定配置。"""
import argparse
import json
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT/"src"))
from knowledge.fact_distill import build_edition
from knowledge.fact_intake import native_facts
from knowledge.fact_store import commit_facts, load_facts, read
from knowledge.frozen_export import Deployment, check_kit, checked_edition, export, freeze


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    commands=parser.add_subparsers(dest="command",required=True)
    collect=commands.add_parser("collect",help="核验登记和原生文件，导入一张工单")
    for name in ("run","proof","registry","registry-sha","store"):
        collect.add_argument("--"+name, required=True)
    make=commands.add_parser("freeze",help="按全部同条件证据生成冻结版及独立审计清单")
    make.add_argument("--kind",choices=("tool","budget"),required=True)
    make.add_argument("--profile",type=Path,required=True)
    make.add_argument("--store",type=Path,required=True)
    copy=commands.add_parser("export",help="导出冻结版、开关配置和依赖摘要")
    for name in ("store","edition","profile","output"):
        copy.add_argument("--"+name,required=True)
    check=commands.add_parser("check",help="离开原库校验导出清单和指定版本")
    check.add_argument("--kit",required=True)
    check.add_argument("--edition",required=True)
    status=commands.add_parser("status",help="显示指定冻结版内容或已导入数量")
    status.add_argument("--store",type=Path,required=True)
    status.add_argument("--edition")
    args=parser.parse_args()
    if args.command=="collect":
        item=native_facts(args.run,args.proof,args.registry,args.registry_sha)
        result={"fact":commit_facts(args.store,item),"split":item["split"],"decisions":len(item["facts"])}
    elif args.command=="freeze":
        asset,receipt=build_edition(load_facts(args.store),args.kind,Deployment(args.profile,args.kind))
        result={"edition":freeze(args.store,asset,receipt),"entries":len(asset["entries"]),"pairs":len(receipt["pairs"])}
    elif args.command=="export":
        result=export(args.store,args.edition,args.profile,args.output)
    elif args.command=="check":
        result=check_kit(args.kit,args.edition)
    elif args.edition:
        result=read(checked_edition(args.store,args.edition))
    else:
        result={split:len(read(args.store/split/"index.json")) if (args.store/split/"index.json").exists() else 0
                for split in ("train","review")}
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()

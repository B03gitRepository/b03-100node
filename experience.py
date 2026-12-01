"""从已核验工单中显式采集、冻结、查询和导出经验（常规运行工单不写经验库，仅按配置读取）。"""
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
    collect=commands.add_parser("collect",help="核验工单与登记索引，将单张工单导入经验库")
    collect.add_argument("--run",required=True,help="已完成的工单输出目录路径")
    collect.add_argument("--proof",required=True,help="对应工单的严格核验报告 JSON（由 run.py verify --strict-source 生成）")
    collect.add_argument("--registry",required=True,help="训练/复盘工单登记索引 JSON 路径")
    collect.add_argument("--registry-sha",required=True,help="登记索引文件的预期 SHA-256 摘要")
    collect.add_argument("--store",required=True,help="本地经验事实库目录路径")
    make=commands.add_parser("freeze",help="按库内全部同条件对照证据生成冻结经验版及审计清单")
    make.add_argument("--kind",choices=("tool","budget"),required=True,help="经验类型：tool（选工具建议）或 budget（规则搜索预算建议）")
    make.add_argument("--profile",type=Path,required=True,help="配套部署配置模板 JSON 路径")
    make.add_argument("--store",type=Path,required=True,help="本地经验事实库目录路径")
    copy=commands.add_parser("export",help="导出独立的冻结经验部署包（含经验资产与开/关配置）")
    copy.add_argument("--store",required=True,help="本地经验事实库目录路径")
    copy.add_argument("--edition",required=True,help="待导出的冻结经验版 SHA-256 版本号")
    copy.add_argument("--profile",required=True,help="配套部署配置模板 JSON 路径")
    copy.add_argument("--output",required=True,help="导出部署包的目标新目录路径")
    check=commands.add_parser("check",help="不依赖原经验库，独立校验导出部署包的完整性与版本号")
    check.add_argument("--kit",required=True,help="已导出的冻结经验部署包目录路径")
    check.add_argument("--edition",required=True,help="预期冻结经验版 SHA-256 版本号")
    status=commands.add_parser("status",help="查看已导入工单计数，或输出指定冻结版的具体内容")
    status.add_argument("--store",type=Path,required=True,help="本地经验事实库目录路径")
    status.add_argument("--edition",help="可选：指定冻结经验版 SHA-256 以查看详细条目")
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

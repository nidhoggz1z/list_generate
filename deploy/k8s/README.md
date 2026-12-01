# 材料清单 K8s 独立交付（SIT / PI / UAT / 生产）

部署方式参考 shb-delivery-deploy：解压部署包 → 导入镜像 → 推送 Harbor → 应用服务 YAML → 等待就绪。命名空间是 `agent2`，所有操作只涉及材料清单项目的资源。不生成或要求额外的校验文件。

## 选择环境和镜像地址

回调或影像使用主备地址时，在所选环境的 `material-checklist.yaml` 的 `stringData` 中用空格分隔多个 URL。影像配置多个地址时，`IMAGE_PLATFORM_GATEWAY_URL` 填写 HiAgent 转换插件可访问的高码入口。走 Ingress 时，入口需带 `/material-checklist` 前缀。格式和超时规则见 [高码配置](../../DEPLOYMENT.md#高码配置)。

四套配置分别位于 `k8s/sit/`、`k8s/pi/`、`k8s/uat/`、`k8s/prod/`，命名空间均为 `agent2`。通过 `DEPLOY_ENV=sit|pi|uat|prod` 选择打包的 YAML，默认 `sit`。四套配置用于各自的集群；执行前确认目标 context，不能在同一集群的 `agent2` 同时部署多套同名服务。

每个环境使用独立的镜像清单：

| 环境 | 镜像清单 |
| --- | --- |
| SIT | `deploy/k8s/images-sit.txt` |
| PI | `deploy/k8s/images-pi.txt` |
| UAT | `deploy/k8s/images-uat.txt` |
| 生产 | `deploy/k8s/images-prod.txt` |

每个文件只放一行，包含实际 Harbor 地址、项目路径、镜像名和 tag。构建、导出、现场推送及生成的部署 YAML 均使用所选清单的完整值，不额外拼接 Harbor，也不覆盖 tag。部署包只携带所选环境的镜像清单，并通过包内 `ENVIRONMENT` 记录让现场脚本自动选择；现场仍直接运行 `run-all.sh`。

PI 镜像仓库为 `10.240.24.11`，UAT 镜像仓◊库为 `10.208.11.33`，路径均为 `agents/shb/material-checklist-dify:v1`。生产镜像清单仍用 `FIXME_` 占位；准备交付前必须填入实际完整镜像名，否则脚本会退出。同时填写所选环境 `material-checklist.yaml` 中的 HiAgent URL、API Key、CP 回调及影像参数。源 YAML 的 `image` 是模板值，打包时自动用对应镜像清单的完整值替换，无需手动保持两处一致。真实凭据不要提交到 Git。

例如准备 PI 交付：

```bash
vi deploy/k8s/images-pi.txt
vi k8s/pi/material-checklist.yaml
DEPLOY_ENV=pi bash deploy/k8s/prepare-bank.sh
```

生产使用 `DEPLOY_ENV=prod`、`deploy/k8s/images-prod.txt` 和 `k8s/prod/material-checklist.yaml`。假设镜像 tag 为 `v1`，PI 准备包是 `dist/material-checklist-bank-pi-v1.tar.gz`，生产是 `dist/material-checklist-bank-prod-v1.tar.gz`。解压后构建命令仍是 `bash deploy/k8s/make-package.sh`，脚本自动读取准备包中记录的环境，分别输出到 `dist/k8s-pi-v1/`、`dist/k8s-prod-v1/`。每个环境使用独立的解包目录。

UAT 的服务配置与 PI 相同，独立保存在 `k8s/uat/`，镜像使用 `deploy/k8s/images-uat.txt`。准备 UAT 交付：

```bash
DEPLOY_ENV=uat bash deploy/k8s/prepare-bank.sh
```

生成 `dist/material-checklist-bank-uat-v1.tar.gz`，上传到 11.33 的独立目录并解压：

```bash
tar -xzf material-checklist-bank-uat-v1.tar.gz
cd material-checklist-bank
bash deploy/k8s/make-package.sh
```

脚本自动读取包内 `BANK_ENV=uat`，输出到 `dist/k8s-uat-v1/`。将该目录全部交付物复制到 UAT 安装目录，再执行 `KUBE_CONTEXT=<UAT实际context> bash /haw/lwh-install/run-all.sh`。部署包通过 `ENVIRONMENT=uat` 自动选择镜像清单，无需现场再传 `DEPLOY_ENV`。切换环境或更新交付物时，先备份移走旧解包目录和旧镜像文件，再使用完整新包；`run-all.sh` 会沿用已有解包目录，不会用新压缩包覆盖它。


在 material-checklist-bank/dist/k8s-uat-v1 下面会生成一个run-all.sh和两个tar.gz包，
运行
```bash
bash run-all.sh
```

支持一直使用 `v1`：主服务和临时准备 Pod 均使用 `imagePullPolicy: Always`，启动时检查 Harbor 中该 tag 的当前镜像。已有部署即使 YAML 未变化，也会先检查任务队列，确认无待处理或运行中任务后重启服务；执行前暂停调用方的新任务，单副本重启期间服务会短暂中断。配置有变化时沿用原有的备份、停止和初始化流程。

每次发布须替换完整的新镜像包；若使用分片，先备份移走安装目录内旧的 `material-checklist-images.tar.gz` 和旧分片，再复制新分片。安装脚本优先导入整包，留下旧整包会重新推送旧镜像。同 tag 更新后，镜像名仍为 `v1`，请通过 Pod 的 `imageID` 或容器内实际文件核对更新。

## 统一 PI V2 的内置规则镜像

两个 Dockerfile 现在将规则打入 `/app/rules`，仅接收 Word 材料清单和话术库 Excel，构建时校验全部规则可读；麒麟镜像以 appuser 完成检查。PI 镜像清单使用 `10.240.24.11/agents/shb/material-checklist-dify:v2`。准备包已包含规则及校验模块。

在联网机准备 `DEPLOY_ENV=pi VERSION=v2 bash deploy/k8s/prepare-bank.sh`，然后在 PI 的 `10.240.24.11` 构建。将更新后的物料镜像与 loan-assistant 镜像统一 `docker save`、压缩并切片。交付仓库的 V2 PI 默认不再需要本项目的 `material-checklist-deploy.tar.gz`，运行于 `agent`，直接使用镜像规则，保留任务数据目录。请使用统一部署包入口；本目录独立部署脚本仍为兼容旧 `agent2` 外置规则流程，不用于此次统一 PI 部署。

本次 PI 的构建和部署都在 `10.240.24.11`，无需到 11.33 构建。构建脚本只使用已加载的本地麒麟基座，缺失时停止；`BANK_BASE` 默认值中的 10.208.11.33 是镜像标签的一部分，不代表执行机器。若本地基座名称不同，通过 `BANK_BASE=<完整镜像名>` 覆盖。

## 使用 loan-assistant 的 runner 发布材料清单镜像

在联网机准备对应 Harbor 的源码包。仓库前缀和镜像 tag 写入包内清单。

```bash
# 11.33
bash deploy/k8s/bank-release.sh prepare --tag v1
# 24.11
bash deploy/k8s/bank-release.sh prepare --tag v1 --rp 10.240.24.11/agents/shb
```

把 `dist/bank-release/<Harbor IP>/bank-prep-material-checklist-<tag>.tar.gz` 上传到对应环境，使用现场的 `loan-assistant/scripts/bank-release-runner.sh`。运行账号需要 Docker 权限和目标 Harbor 的推送权限。

```bash
bash bank-release-runner.sh publish bank-prep-material-checklist-v1.tar.gz
```

如果 runner 工作目录已有 loan-assistant 的 `builds/v1`，发布前执行 `bash bank-release-runner.sh configure --work-dir "$HOME/bank-release-material-checklist"`，为材料清单保留独立的构建记录。该设置会用于之后运行的 runner 命令，回到 loan-assistant 发布时切回原工作目录。

目标机需预先加载 Linux amd64 的麒麟 Python 3.12 基座。默认使用 `10.208.11.33/k8s/kylinv10sp3-python312-ssh:latest`。现场基座标签不同时，通过 `BANK_BASE` 指定本地完整镜像名。将 `publish` 换为 `build` 可以先验证离线构建。

镜像内的 Word 清单和话术库在 `/app/rules`，GRC 清单在 `/app/rules/grc`。K8s 上线时将工作负载的 `image` 更新为 `<Harbor IP>/agents/shb/material-checklist-dify:<tag>`。如果工作负载将外部目录挂载到 `/app/rules`，要从该挂载目录提供 `grc/`，或将 `GRC_RULES_DIR` 配置为实际挂载的 GRC 清单目录。

本次 PI 的源码准备包和统一部署物料不要求 `.sha256`、`SHA256SUMS` 或手工 SHA256 校验步骤；直接解压构建，保留脚本内部规则/配置摘要及压缩包完整性检查。

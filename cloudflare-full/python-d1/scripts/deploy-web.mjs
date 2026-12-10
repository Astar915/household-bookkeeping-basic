import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";

const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),"../..");
const targets=[
  "python-d1/wrangler.engine-a.jsonc",
  "python-d1/wrangler.engine-b.jsonc",
  "python-d1/workflow/wrangler.web.jsonc",
  "python-d1/wrangler.web.jsonc",
];
for(const config of targets){
  const result=spawnSync(process.execPath,[path.join(root,"node_modules/wrangler/bin/wrangler.js"),
    "deploy","--config",config],{cwd:root,stdio:"inherit"});
  if(result.status!==0)process.exit(result.status||1);
}

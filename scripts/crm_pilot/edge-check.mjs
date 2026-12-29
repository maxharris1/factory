// Local unauthenticated requests. Never follow a redirect or emit response bodies.
import { request } from "node:http";
const slot = process.env.FACTORY_LANE_SLOT;
const port = slot === "0" ? 54341 : 54421;
const target = `http://127.0.0.1:${port}`;
if(process.env.VITE_SUPABASE_URL!==target || !["0","4"].includes(slot)){
  console.error("edge_target=refused");
  process.exit(2);
}
async function probe(name) {
  const controller=new AbortController();
  const timer=setTimeout(()=>controller.abort(),60000);
  try {
    return await new Promise(resolve=>{
      const r=request({hostname:"127.0.0.1",port,path:"/functions/v1/"+name,
        method:"GET",signal:controller.signal,agent:false},res=>{
          const status=res.statusCode;
          let body="";
          res.setEncoding("utf8");
          res.on("error",()=>resolve("response-error"));
          res.on("data",chunk=>{
            if(body.length+chunk.length>8192) {resolve("oversize");res.destroy();return;}
            body+=chunk;
          });
          res.on("end",()=>{
            try {
              const data=JSON.parse(body);
              if(status===401 && data.status===401 && data.message==="Error: Missing authorization header")
                return resolve("ready");
              if(status===503 && data.code==="BOOT_ERROR") return resolve("boot-error");
            }catch{}
            resolve("unexpected-http-"+status);
          });
        });
      r.on("error",()=>resolve(controller.signal.aborted?"timeout":"connection-error"));
      r.end();
    });
  }finally{clearTimeout(timer);}
}
for(const name of ["google-connect","users"]){
  const result=await probe(name);
  console.log("edge_"+name.replace("-","_")+"="+result);
  if(result!=="ready")process.exitCode=1;
}

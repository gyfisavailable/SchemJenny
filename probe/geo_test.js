const out={};
const info = await eda.dmt_Project.getCurrentProjectInfo();
const pid = info.uuid;
const call = async (page, compId) => {
  try {
    const r = await eda.sch_SourcePin.getGeometry({
      projectId: pid, schematicName:"Schematic1", pageName: page, primitiveId: compId
    });
    return JSON.stringify(r).slice(0, 500);
  } catch(e){ return 'ERR: ' + String(e && e.message || e); }
};
out.p2_C10 = await call("P2", "34ab7a82cd198b59");
out.p1_probe = await call("P1", "34ab7a82cd198b59");
out.p2_comp = JSON.stringify(await eda.sch_SourcePrimitiveComponent.get({
  projectId: pid, schematicName:"Schematic1", pageName:"P2", primitiveId:"34ab7a82cd198b59"
})).slice(0, 700);
return out;

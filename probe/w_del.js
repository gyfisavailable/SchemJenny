const out={};
try{
  const r = await eda.sch_SourcePrimitiveWire.remove({
    projectId:"17411c8b1b2ee49f2e951d89e15f1c3e75b74b2dbb9c8d4726512317ac60a635",
    schematicName:"Schematic1", pageName:"P2",
    primitiveId:"9b358cbf28602055"
  });
  out.remove = JSON.stringify(r);
}catch(e){ out.err = String(e&&e.message||e); }
try{ await eda.sch_SourceDocument.waitForPersistReady(); out.persisted=true; }catch(e){ out.perr=String(e.message||e); }
return out;

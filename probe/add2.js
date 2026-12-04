let out={};
try{
  const r = await eda.sch_SourcePrimitiveWire.add({
    projectId: "fedcba9876543210",
    schematicName: "Sch1",
    pageName: "Sch1",
    line: [100,100,140,100],
    net: "TEST_NET"
  });
  out.add = JSON.stringify(r);
}catch(e){ out.err = String(e && e.message || e); }
try{
  if (eda.sch_SourceDocument.waitForPersistReady) { await eda.sch_SourceDocument.waitForPersistReady(); out.persisted=true; }
}catch(e){ out.perr = String(e.message||e); }
return out;

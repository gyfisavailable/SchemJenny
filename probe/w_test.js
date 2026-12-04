const out = {};
const info = await eda.dmt_Project.getCurrentProjectInfo();
out.projectId = info.uuid;
out.schematics = (info.data||[]).map(b => (b.schematic ? {name:b.schematic.name, pages:(b.schematic.page||[]).map(p=>p.name)} : null));
try {
  const r = await eda.sch_SourcePrimitiveWire.add({
    projectId: info.uuid,
    schematicName: "Schematic1",
    pageName: "P2",
    line: [600, 400, 640, 400],
    net: "W1TEST"
  });
  out.add = JSON.stringify(r);
} catch(e) { out.addErr = String(e && e.message || e); }
try { await eda.sch_SourceDocument.waitForPersistReady(); out.persisted = true; } catch(e){ out.perr = String(e.message||e); }
return out;

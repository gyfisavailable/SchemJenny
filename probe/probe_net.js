let out = {};
try {
  const nl = await eda.sch_Netlist.getNetlist();
  out.netlistType = typeof nl;
  out.netlistSample = JSON.stringify(nl).slice(0, 600);
} catch (e) { out.netlistError = String(e && e.message || e); }
return out;

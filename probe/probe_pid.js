const keys = Object.keys(eda);
let out = { projectKeys: keys.filter(k => /proj|Proj/i.test(k)), sysKeys: keys.filter(k => /^sys_/.test(k)) };
try {
  if (eda.dmt_Project) {
    out.dmtProject = Object.keys(eda.dmt_Project);
  }
} catch(e) { out.e1 = String(e.message||e); }
return out;

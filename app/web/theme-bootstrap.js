(function () {
  const themes = {
    noir: {
      bg: "#0c0b09", panel: "#15130f", panel2: "#1b1812", panel3: "#262116",
      panel3a: "#262116cc", badge: "#0c0b09d9", line: "#30291b", line2: "#423721",
      accent: "#c89b3c", accentStrong: "#9d7427", accentDim: "#2b2312",
      gold: "#e8c96d", folder: "#b78e42", text: "#f2eee4", muted: "#a19a8c",
      muted2: "#7d776c", scheme: "dark"
    },
    ocean: {
      bg: "#07141d", panel: "#0d202b", panel2: "#122a38", panel3: "#193747",
      panel3a: "#193747d8", badge: "#061119d9", line: "#1c3949", line2: "#285065",
      accent: "#28b7c8", accentStrong: "#178b9d", accentDim: "#103641",
      gold: "#70d8df", folder: "#4eb4c1", text: "#eaf7f8", muted: "#8eabb4",
      muted2: "#688995", scheme: "dark"
    },
    violet: {
      bg: "#12101a", panel: "#1a1724", panel2: "#211d2e", panel3: "#2c263d",
      panel3a: "#2c263dd8", badge: "#0e0c15dc", line: "#342e47", line2: "#473e60",
      accent: "#8d78e8", accentStrong: "#6955c6", accentDim: "#2b234d",
      gold: "#b9a8ff", folder: "#8d7bd0", text: "#f1eefb", muted: "#a39bb6",
      muted2: "#7d758f", scheme: "dark"
    },
    forest: {
      bg: "#08110d", panel: "#101b15", panel2: "#152219", panel3: "#1d3025",
      panel3a: "#1d3025d8", badge: "#07100bdc", line: "#263a2d", line2: "#365341",
      accent: "#56bd88", accentStrong: "#318c61", accentDim: "#173725",
      gold: "#c8d76e", folder: "#72a982", text: "#edf7f0", muted: "#93aa9a",
      muted2: "#6e8977", scheme: "dark"
    },
    cloud: {
      bg: "#edf1f5", panel: "#ffffff", panel2: "#f5f7fa", panel3: "#e8edf3",
      panel3a: "#e8edf3e8", badge: "#1d2c3dcc", line: "#d9e0e8", line2: "#c4ceda",
      accent: "#5576ad", accentStrong: "#3f5f96", accentDim: "#dfe8f6",
      gold: "#a47828", folder: "#7489a5", text: "#202934", muted: "#667381",
      muted2: "#88939f", scheme: "light"
    }
  };
  const names = {noir: "黑金", ocean: "深海蓝青", violet: "石墨紫", forest: "松林绿", cloud: "云雾白"};
  const cssNames = {
    bg: "--bg", panel: "--panel", panel2: "--panel-2", panel3: "--panel-3",
    panel3a: "--panel-3a", badge: "--badge-bg", line: "--line", line2: "--line-2",
    accent: "--accent", accentStrong: "--accent-strong", accentDim: "--accent-dim",
    gold: "--gold", folder: "--folder", text: "--text", muted: "--muted", muted2: "--muted-2"
  };

  function normalize(value) {
    return Object.prototype.hasOwnProperty.call(themes, value) ? value : "noir";
  }

  let version=0;
  function apply(theme, remember) {
    const id = normalize(theme);
    const root = document.documentElement;
    const tokens = themes[id];
    if(root.dataset.uiTheme!==id)version++;
    root.dataset.uiTheme = id;
    root.style.colorScheme = tokens.scheme;
    Object.entries(cssNames).forEach(([key, cssName]) => root.style.setProperty(cssName, tokens[key]));
    if (remember) {
      try {
        localStorage.setItem("miying_ui_theme", id);
        localStorage.removeItem("miying_ui_mode");
      } catch (e) {}
    }
    return id;
  }

  let initial = "noir";
  try {
    initial = localStorage.getItem("miying_ui_theme") ||
      (localStorage.getItem("miying_ui_mode") === "light" ? "cloud" : "noir");
  } catch (e) {}
  function pendingSave(){try{const value=JSON.parse(localStorage.getItem('miying_ui_theme_pending')||'null');return value&&Date.now()-value.started<60000?value:null}catch{return null}}
  window.MiyingTheme={get version(){return version},get hasPending(){return !!pendingSave()},beginSave(theme){const token=Date.now()+'-'+Math.random().toString(36).slice(2);try{localStorage.setItem('miying_ui_theme_pending',JSON.stringify({theme,token,started:Date.now()}))}catch{}return token},finishSave(token){try{if(pendingSave()?.token===token)localStorage.removeItem('miying_ui_theme_pending')}catch{}},applyServer(theme,requestVersion){if(requestVersion===version&&!pendingSave())apply(theme,true)}};
  window.addEventListener("storage",event=>{if(event.key==="miying_ui_theme"&&event.newValue){if(typeof window.applyUiPreferences==="function")window.applyUiPreferences(undefined,event.newValue,false);else apply(event.newValue,false)}});
  window.MIYING_THEMES = themes;
  window.MIYING_THEME_NAMES = names;
  window.applyMiyingTheme = apply;
  apply(initial, false);
})();

/*
 * 流程编辑器前端逻辑（纯原生 JavaScript，无构建步骤、无框架依赖）。
 *
 * 为什么不用 React/Vue 之类的框架：
 *   - 生产环境是打包进 Docker 的嵌入式设备，不保证有 Node.js/npm 环境来做构建，
 *     用纯浏览器原生能跑的代码，`flow_editor/` 目录复制到哪里都能直接打开。
 *   - 编辑器逻辑本身并不复杂（增删节点/边、拖拽、表单渲染），没有必要为此引入
 *     一整套框架 + 构建链路。
 *
 * 注意：目标运行环境的 JS 引擎可能不支持较新的 ES2020+ 语法（可选链 `?.`、
 * 空值合并 `??`），本文件统一使用更保守的写法（显式 if 判断 / 三元表达式）。
 *
 * 整体结构：
 *   1. 全局状态 state
 *   2. api() 通用请求封装
 *   3. 项目/流程加载
 *   4. 画布渲染（节点 + 边）与交互（拖拽移动、连线、删除）
 *   5. 属性检查器（根据节点类型 schema 动态生成表单）
 *   6. 工具栏动作：新建 / 保存 / 校验 / 演练
 *   7. 演练：流式接收节点事件并高亮
 *   8. 交互式使用说明（线框高亮带路）
 */

(function () {
  "use strict";

  // ── 1. 全局状态 ──────────────────────────────────────────────────────────

  var state = {
    project: null,
    flowId: null,
    nodeTypes: {},            // { type: {label, category, fields, outputs} }
    graph: { nodes: [], edges: [] },
    selectedNodeId: null,     // 只选中一个功能块时，属性面板编辑这一块
    selectedNodeIds: [],      // 框选时的功能块；只有一块时与 selectedNodeId 相同
    selectedEdgeId: null,     // 点中的一条连线（和功能块选中互斥）
    selectedEdgeIds: [],      // 框选时，两端都在框内的连线
    nextIdCounter: 1,
    dirty: false,             // 画布有未保存修改（切换流程/关页面前据此拦截）
    exclusiveEnabled: true,   // 本项目是否只允许一份流程激活（WRC/CONST）
    authToken: null,          // 登录令牌，存 sessionStorage：关掉标签页即失效
    principal: null,          // 当前身份 { role, role_label, permissions, allowed_projects }
    loginRequired: false,     // 后端是否配了口令/账号（没配则不显示登录入口）
    loginMode: "off",         // key=只要口令 / user=账号+口令 / both=可切换 / off=未启用
    sessionMinutes: 480,      // 无操作多久自动退出，登录框里要说明
    enabledById: {},          // { flowId: true/false } 下拉框「激活」标记
    roleById: {},             // { flowId: 'entry' | 'subflow' } 子流程没有独立入口，不能激活
    zoom: 1,                  // 画布缩放比，1 = 100%
    dryrunActive: false,
    dryrunAbort: null,
    proposal: null,           // 正在预览的修改提案；接受前不写入保存
    draftSubflows: {},        // 提案里新建、尚未保存的子流程，演练时一并提交
    lastCheckError: "",
    assistantSession: "",
  };

  // ── 功能区块配色 ────────────────────────────────────────────────────────
  //
  // 按节点 schema 的 category 给节点上色，让"控制流 / 机器人动作 / ..."在画布上
  // 一眼能分辨。已知分类显式指定颜色（保证同一分类在面板和画布上颜色一致）；
  // 项目自定义的新分类落到 FALLBACK_PALETTE，按分类名排序稳定取色，
  // 避免每次刷新颜色乱跳。
  var CATEGORY_COLORS = {
    "控制流": "#4c8dff",
    "数据": "#4ec5c1",
    "机器人动作": "#35c471",
    "流程辅助": "#c07cf0",
    "状态记录": "#f2c14e",
  };
  var FALLBACK_PALETTE = ["#e0794a", "#4ec5c1", "#d4649a", "#8a94f0", "#9fbf3f"];

  function categoryColor(cat) {
    if (!cat) return "#7a7f92";
    if (CATEGORY_COLORS[cat]) return CATEGORY_COLORS[cat];
    var unknown = {};
    Object.keys(state.nodeTypes).forEach(function (t) {
      var c = state.nodeTypes[t].category;
      if (c && !CATEGORY_COLORS[c]) unknown[c] = true;
    });
    var idx = Object.keys(unknown).sort().indexOf(cat);
    return FALLBACK_PALETTE[(idx < 0 ? 0 : idx) % FALLBACK_PALETTE.length];
  }

  function nodeColor(node) {
    var schema = state.nodeTypes[node.type];
    return categoryColor(schema ? schema.category : null);
  }

  var dragState = null;       // 拖动节点时的临时状态
  var connectState = null;    // 拉线时的临时状态
  var panState = null;        // 拖动画布空白处平移视图
  var marqueeState = null;    // 空白处拖出的框选矩形（图坐标）
  var marqueeClickBlock = 0;  // 框选松手后的一小段时间里，忽略落在连线上的 click

  function $(sel) { return document.querySelector(sel); }
  function $all(sel) { return Array.prototype.slice.call(document.querySelectorAll(sel)); }

  // ── 2. API 封装 ──────────────────────────────────────────────────────────

  function authHeaders(extra) {
    var headers = extra ? Object.assign({}, extra) : {};
    if (state.authToken) headers["X-Auth-Token"] = state.authToken;
    return headers;
  }

  function api(path, method, body) {
    var headers = authHeaders(body ? { "Content-Type": "application/json" } : null);
    return fetch(path, {
      method: method || "GET",
      headers: headers,
      body: body ? JSON.stringify(body) : undefined,
    }).then(function (resp) {
      if (resp.status === 403) {
        // 越权：后端已经拦下了。刷新一次身份，把界面按钮同步成当前角色该有的样子
        return resp.json().catch(function () { return {}; }).then(function (res) {
          if (res.principal) applyPrincipal(res.principal);
          log(res.message || "当前身份没有此操作的权限", "failure");
          throw new Error(res.message || "没有权限");
        });
      }
      return resp.json().catch(function () {
        if (resp.status === 404) {
          throw new Error("读取位姿接口不存在 (HTTP 404)。请重启 Flow API（python3 -m network.flow_api_server）后再试");
        }
        throw new Error("服务器返回了非 JSON 响应 (HTTP " + resp.status + ")");
      });
    });
  }

  function projectBase() {
    return "/api/projects/" + encodeURIComponent(state.project);
  }

  function log(text, cls) {
    var line = document.createElement("div");
    line.className = "log-line" + (cls ? " " + cls : "");
    var ts = new Date().toLocaleTimeString();
    line.textContent = "[" + ts + "] " + text;
    var body = $("#log-body");
    body.appendChild(line);
    body.scrollTop = body.scrollHeight;
  }

  function setStatus(text, cls) {
    var el = $("#status-text");
    el.textContent = text;
    el.className = "status" + (cls ? " " + cls : "");
  }

  // ── 未保存修改的标记与拦截 ──────────────────────────────────────────────
  //
  // 画布上的任何改动（增删节点/连线、改参数、拖动位置）都只存在于浏览器内存里，
  // 不点"保存"就不会写回服务器。这里用一个 dirty 标记统一管理：
  //   - 流程下拉框里追加"（未保存）"，让人一眼看出当前状态
  //   - 切换流程/项目、关闭页面前弹窗拦截，避免辛苦连的线白连

  function markDirty() {
    if (!state.dirty) {
      state.dirty = true;
      updateUnsavedUi();
    }
  }

  function markClean() {
    state.dirty = false;
    updateUnsavedUi();
  }

  // ── 画布撤销 / 重做（Ctrl+Z、Ctrl+Y / Ctrl+Shift+Z）────────────────────
  // 每次改图之前拍一份快照。弹窗里的文本框不拦截，交给浏览器自己的撤销。
  var UNDO_LIMIT = 50;
  var undoStack = [];
  var redoStack = [];
  var undoSuspended = false;

  function cloneGraph(graph) {
    return JSON.parse(JSON.stringify(graph || { nodes: [], edges: [] }));
  }

  function resetUndo() {
    undoStack = [];
    redoStack = [];
  }

  function captureUndo() {
    if (undoSuspended) return;
    undoStack.push(cloneGraph(state.graph));
    if (undoStack.length > UNDO_LIMIT) undoStack.shift();
    redoStack = [];
  }

  function graphContainsId(id, kind) {
    if (!id) return false;
    var list = kind === "edge" ? state.graph.edges : state.graph.nodes;
    for (var i = 0; i < (list || []).length; i++) {
      if (list[i].id === id) return true;
    }
    return false;
  }

  function applyGraphSnapshot(snap) {
    undoSuspended = true;
    state.graph = cloneGraph(snap);
    state.selectedNodeIds = (state.selectedNodeIds || []).filter(function (id) {
      return graphContainsId(id, "node");
    });
    state.selectedEdgeIds = (state.selectedEdgeIds || []).filter(function (id) {
      return graphContainsId(id, "edge");
    });
    if (state.selectedNodeIds.length > 1) state.selectedNodeId = null;
    else if (state.selectedNodeIds.length === 1) state.selectedNodeId = state.selectedNodeIds[0];
    else if (!graphContainsId(state.selectedNodeId, "node")) state.selectedNodeId = null;
    if (!graphContainsId(state.selectedEdgeId, "edge")) state.selectedEdgeId = null;
    renderCanvas();
    renderInspector();
    markDirty();
    undoSuspended = false;
  }

  function undoEdit() {
    if (!undoStack.length) {
      setStatus("没有可撤销的操作");
      return;
    }
    redoStack.push(cloneGraph(state.graph));
    applyGraphSnapshot(undoStack.pop());
    setStatus("已撤销");
  }

  function redoEdit() {
    if (!redoStack.length) {
      setStatus("没有可重做的操作");
      return;
    }
    undoStack.push(cloneGraph(state.graph));
    applyGraphSnapshot(redoStack.pop());
    setStatus("已重做");
  }

  function isModalTextTarget(el) {
    if (!el || !el.closest) return false;
    if (!el.closest(".modal-box")) return false;
    var tag = (el.tagName || "").toLowerCase();
    return tag === "input" || tag === "textarea" || tag === "select" || !!el.isContentEditable;
  }

  function isTextEntry(el) {
    if (!el) return false;
    var tag = (el.tagName || "").toLowerCase();
    if (tag === "textarea" || tag === "select") return true;
    if (tag === "input") {
      var t = (el.type || "text").toLowerCase();
      return t !== "button" && t !== "checkbox" && t !== "radio" && t !== "submit";
    }
    return !!el.isContentEditable;
  }

  // 项目/流程下拉框焦点还在时，Ctrl+C 不是在复制下拉文字。那种情况仍交给画布复制。
  function isTypingTarget(el) {
    if (!el) return false;
    var tag = (el.tagName || "").toLowerCase();
    if (tag === "textarea") return true;
    if (tag === "input") {
      var t = (el.type || "text").toLowerCase();
      return t !== "button" && t !== "checkbox" && t !== "radio" && t !== "submit";
    }
    return !!el.isContentEditable;
  }

  function updateUnsavedUi() {
    var sel = $("#sel-flow");
    if (sel) {
      for (var i = 0; i < sel.options.length; i++) {
        var opt = sel.options[i];
        var tags = [];
        if (state.roleById[opt.value] === "subflow") tags.push("子流程");
        else if (state.enabledById[opt.value]) tags.push("激活");
        if (state.dirty && opt.value === state.flowId) tags.push("未保存");
        opt.textContent = opt.value + (tags.length ? "（" + tags.join("·") + "）" : "");
      }
    }
    var btn = $("#btn-save");
    if (btn) {
      btn.classList.remove("save-dirty", "save-clean");
      btn.classList.add(state.dirty ? "save-dirty" : "save-clean");
      // 按钮因无权限而置灰时，保留权限说明——否则用户只看到按钮点不动、不知道为什么
      if (!btn.classList.contains("no-perm")) {
        btn.title = state.dirty
          ? "有未保存修改，点击写入服务器。画布可用 Ctrl+Z 撤销、Ctrl+Y 重做。"
          : "当前流程已保存。画布可用 Ctrl+Z 撤销、Ctrl+Y 重做。";
      }
    }
    var enBtn = $("#btn-flow-enabled");
    if (enBtn) {
      var isSub = state.roleById[state.flowId] === "subflow";
      var on = !isSub && !!(state.flowId && (state.graph.enabled || state.enabledById[state.flowId]));
      // 无权限时保持禁用：applyPermissionsToUi 打了 no-perm 标记
      enBtn.disabled = !state.flowId || isSub || enBtn.classList.contains("no-perm");
      enBtn.classList.toggle("flow-on", on);
      enBtn.classList.toggle("flow-off", !on);
      enBtn.textContent = isSub ? "— 子流程" : (on ? "● 已激活" : "○ 激活");
      if (enBtn.classList.contains("no-perm")) {
        // 无权限的说明优先，理由同 #btn-save
      } else enBtn.title = isSub
        ? "子流程由别的流程用「调用子流程」节点调用，没有自己的启动入口，不需要激活。"
        : on
        ? (state.exclusiveEnabled
            ? "这条命令只会跑这份流程。再点一次关闭激活。"
            : "这份流程会响应对应的外部命令。再点一次关闭激活。")
        : "打开后，PROCESS_BEGINS / 对应业务命令才会跑这份图。新建的备选/测试图默认不激活。";
    }
  }

  /**
   * 有未保存修改时先弹窗询问；没有就直接执行 onProceed。
   * 三个选项分别对应"先存再走 / 丢弃改动 / 留在原地"。
   */
  function guardUnsaved(onProceed, onCancel) {
    if (!state.dirty) { onProceed(); return; }
    showModal({
      title: "有未保存的修改",
      message: "流程 '" + (state.flowId || "（未命名）") + "' 有未保存的修改，继续操作会丢失这些改动。",
      buttons: [
        {
          text: "保存并继续", primary: true,
          action: function () {
            saveFlow(function (ok) {
              if (ok) onProceed();
              else if (onCancel) onCancel();
            });
          },
        },
        { text: "放弃修改", danger: true, action: onProceed },
        { text: "取消", action: onCancel },
      ],
    });
  }

  /**
   * 通用模态框。
   * opts: { title, message?, content?(DOM), wide?, buttons: [{text, title, primary, danger, keepOpen, action}] }
   * 按钮的 action 收到一个 close 函数；配了 keepOpen 就得自己决定什么时候关。
   */
  function showModal(opts) {
    var mask = document.createElement("div");
    mask.className = "modal-mask";
    mask.style.zIndex = String(100 + document.querySelectorAll(".modal-mask").length * 10);

    var box = document.createElement("div");
    box.className = "modal-box" + (opts.wide ? " wide" : "") + (opts.className ? " " + opts.className : "");

    var h = document.createElement("h4");
    h.textContent = opts.title;
    box.appendChild(h);

    if (opts.message) {
      var p = document.createElement("p");
      p.textContent = opts.message;
      box.appendChild(p);
    }
    if (opts.content) box.appendChild(opts.content);

    function close() {
      if (mask.parentNode) document.body.removeChild(mask);
    }

    var btnRow = document.createElement("div");
    btnRow.className = "modal-buttons";
    (opts.buttons || []).forEach(function (b) {
      var btn = document.createElement("button");
      btn.textContent = b.text;
      if (b.title) btn.title = b.title;
      if (b.primary) btn.className = "primary";
      if (b.danger) btn.className = "danger";
      btn.addEventListener("click", function () {
        if (!b.keepOpen) close();
        if (b.action) b.action(close);
      });
      btnRow.appendChild(btn);
    });
    box.appendChild(btnRow);

    mask.appendChild(box);
    document.body.appendChild(mask);
    return close;
  }

  // ── 3. 初始化 / 项目与流程加载 ───────────────────────────────────────────

  // ── 身份与权限 ──────────────────────────────────────────────────────────
  //
  // 前端这一层只负责"别让人点到注定被拒的按钮"，真正的拦截在后端逐接口做。
  // 所以这里的隐藏/置灰是体验问题，不是安全边界——绕过它也拿不到额外权限。

  var PERM_LABELS = {
    view: "查看", run_control: "启停调度", dryrun: "演练",
    edit_flow: "改流程图", edit_poses: "改点位",
    edit_robot_config: "改机器人配置", import_export: "导入导出",
  };

  function can(perm) {
    if (!state.principal) return true;   // 身份还没拉到，先不拦，请求真发出去后端会判
    return (state.principal.permissions || []).indexOf(perm) >= 0;
  }

  /** 能不能改当前选中的项目：维护者不限，开发者只能改授权列表里的。 */
  function canEditProject(perm) {
    if (!can(perm)) return false;
    if (!state.principal || state.principal.all_projects) return true;
    var allowed = state.principal.allowed_projects || [];
    return allowed.indexOf(state.project) >= 0;
  }

  function refreshWhoami(announce) {
    return api("/api/auth/whoami").then(function (res) {
      state.loginRequired = !!res.login_required;
      state.loginMode = res.login_mode || "off";
      if (res.session_timeout_minutes) state.sessionMinutes = res.session_timeout_minutes;
      applyPrincipal(res.principal);
      // 进页面时把权限状态说一句。未启用时工具栏上没有任何痕迹，
      // 不说的话"功能到底有没有生效"只能去翻 main.py 的终端日志。
      if (announce) {
        if (!state.loginRequired) {
          log("权限管理未启用，当前可修改全部内容。"
            + "要分级：在本机编辑 PACK_DELETE/auth_accounts.json，"
            + "运行 python3 PACK_DELETE/make_auth_pack.py 后把密封包放到现场", "info");
        } else {
          var p = res.principal || {};
          log("当前身份：" + (p.role_label || "?")
            + (p.anonymous ? "（未登录，点右上角「登录」提权）" : ""), "info");
        }
      }
    }).catch(function () { /* 老后端没这个接口，当作未启用权限 */ });
  }

  function applyPrincipal(principal) {
    state.principal = principal || null;
    updateAuthUi();
    applyPermissionsToUi();
  }

  function updateAuthUi() {
    var box = $("#auth-box");
    if (!box) return;
    // 没配账号 = 权限管理未启用，不显示这一栏，免得让人以为要登录
    if (!state.loginRequired) { box.style.display = "none"; return; }
    box.style.display = "";
    var p = state.principal || {};
    var who = $("#auth-who");
    if (who) {
      // 口令模式下没有账号名，name 就是角色标签，别拼成"开发者（开发者）"
      who.textContent = (p.anonymous || !p.name || p.name === p.role_label)
        ? p.role_label
        : (p.name + "（" + p.role_label + "）");
      var scope = "";
      if (!p.anonymous && !p.all_projects && (p.allowed_projects || []).length) {
        scope = "可改项目：" + p.allowed_projects.join("、");
      } else if (p.all_projects) {
        scope = "可改全部项目";
      }
      who.title = (scope ? scope + "\n" : "") +
        "权限：" + (p.permissions || []).map(function (x) {
          return PERM_LABELS[x] || x;
        }).join("、");
    }
    var btn = $("#btn-auth");
    if (btn) {
      btn.textContent = p.anonymous ? "登录" : "退出";
      btn.classList.toggle("auth-login", !!p.anonymous);
      btn.title = p.anonymous ? "登录后可获得改流程图等权限" : "退出后回到使用者";
    }
  }

  /**
   * 按当前角色说明"为什么这个按钮点不动"。
   * 分两种情况：权限本身没有（该登录/换人），以及权限有但这个项目没授权。
   */
  function permDeniedReason(perm, label) {
    var p = state.principal || {};
    if (!can(perm)) {
      return "当前身份（" + (p.role_label || "?") + "）没有「" + label + "」权限"
        + (p.anonymous ? "，请先登录" : "");
    }
    var allowed = (p.allowed_projects || []).join("、") || "无";
    return "当前身份（" + (p.role_label || "?") + "）没有项目 " + state.project
      + " 的修改权限。已授权的项目：" + allowed;
  }

  /** 把按钮按当前角色置灰，并在 title 里说明原因，避免用户以为按钮坏了。 */
  function applyPermissionsToUi() {
    if (!state.loginRequired) { updateAssistantSettingsUi(); return; }
    var rules = [
      ["#btn-save", canEditProject("edit_flow"), "edit_flow", "改流程图"],
      ["#btn-proposal", canEditProject("edit_flow"), "edit_flow", "改流程图"],
      ["#btn-flow-enabled", canEditProject("edit_flow"), "edit_flow", "改流程图"],
      ["#btn-new-flow", canEditProject("edit_flow"), "edit_flow", "改流程图"],
      ["#btn-dryrun", can("dryrun"), "dryrun", "演练"],
      ["#btn-export", can("import_export"), "import_export", "导入导出"],
    ];
    rules.forEach(function (r) {
      var el = $(r[0]);
      if (!el) return;
      // 记住 HTML 里写的原始说明，恢复权限时要还回去
      if (el.dataset.origTitle === undefined) el.dataset.origTitle = el.title || "";
      var allowed = r[1];
      el.classList.toggle("no-perm", !allowed);
      el.disabled = !allowed;
      el.title = allowed ? el.dataset.origTitle : permDeniedReason(r[2], r[3]);
    });
    // 保存/激活按钮的常规 title 与禁用态由它统一算；no-perm 的会被跳过不覆盖
    updateUnsavedUi();
    updateAssistantSettingsUi();
  }

  function doLoginOrLogout() {
    var p = state.principal || {};
    if (!p.anonymous) {
      api("/api/auth/logout", "POST").then(function (res) {
        state.authToken = null;
        try { sessionStorage.removeItem("flowEditorToken"); } catch (e) {}
        applyPrincipal(res.principal);
        log("已退出登录", "info");
      }).catch(function (e) { log("退出失败: " + e.message, "failure"); });
      return;
    }
    showLoginModal();
  }

    function showLoginModal() {
    var available = state.loginMode || "off";
    var tab = (available === "key") ? "key" : "user";
    if (available === "both") tab = "user";
    var form = document.createElement("div");
    form.className = "login-form";

    var lead = document.createElement("p");
    lead.className = "login-lead";
    form.appendChild(lead);

    if (available === "both") {
      var tabs = document.createElement("div");
      tabs.className = "login-tabs";
      var tabUser = document.createElement("button");
      tabUser.type = "button";
      tabUser.textContent = "账号登录";
      var tabKey = document.createElement("button");
      tabKey.type = "button";
      tabKey.textContent = "口令登录";
      tabs.appendChild(tabUser);
      tabs.appendChild(tabKey);
      form.appendChild(tabs);
    }

    var roles = document.createElement("div");
    roles.className = "login-roles";
    form.appendChild(roles);

    function addField(labelText, type, autocomplete) {
      var lab = document.createElement("label");
      lab.className = "login-field";
      lab.appendChild(document.createTextNode(labelText));
      var input = document.createElement("input");
      input.type = type;
      input.autocomplete = autocomplete;
      lab.appendChild(input);
      form.appendChild(lab);
      return { wrap: lab, input: input };
    }
    var nameField = addField("账号", "text", "username");
    var passField = addField("口令", "password", "current-password");
    var nameInput = nameField.input;
    var passInput = passField.input;

    var err = document.createElement("div");
    err.className = "login-error";
    form.appendChild(err);

    var foot = document.createElement("p");
    foot.className = "login-foot";
    foot.textContent = "关闭本标签页即退出 · 无操作 " + state.sessionMinutes
      + " 分钟自动退出 · 也可随时点右上角「退出」";
    form.appendChild(foot);

    function applyTab() {
      var useAccount = tab === "user";
      nameField.wrap.style.display = useAccount ? "" : "none";
      lead.textContent = useAccount
        ? "用自己的账号登录，改动会记在这个名字下。"
        : "输入开发者或维护者口令即可，口令本身决定身份和可改项目。";
      roles.innerHTML = useAccount
        ? "<div class=\"login-role\"><b>账号</b>每人一个名字，便于对照是谁改了流程图</div>"
        : "<div class=\"login-role\"><b>口令</b>维护者一条；开发者可多条，每条对应不同项目</div>";
      if (available === "both") {
        tabUser.className = useAccount ? "on" : "";
        tabKey.className = useAccount ? "" : "on";
      }
      err.textContent = "";
      setTimeout(function () {
        var focusEl = useAccount ? nameInput : passInput;
        if (focusEl) focusEl.focus();
      }, 0);
    }

    function submit(close) {
      var useAccount = tab === "user";
      var name = useAccount ? (nameInput.value || "").trim() : "";
      var pass = passInput ? passInput.value : "";
      if (!pass || (useAccount && !name)) {
        err.textContent = useAccount ? "请填账号和口令" : "请填口令";
        return;
      }
      err.textContent = "";
      fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: name, password: pass, mode: tab }),
      }).then(function (r) { return r.json().catch(function () { return {}; }); })
        .then(function (res) {
          if (!res.success) {
            err.textContent = res.message || "登录失败";
            if (passInput) { passInput.value = ""; passInput.focus(); }
            return;
          }
          state.authToken = res.token;
          try { sessionStorage.setItem("flowEditorToken", res.token); } catch (e) {}
          applyPrincipal(res.principal);
          close();
          log("已登录：" + res.principal.name + "（" + res.principal.role_label + "）", "success");
        }).catch(function (e) { err.textContent = "登录请求失败: " + e.message; });
    }

    var closeModal = showModal({
      title: "登录",
      content: form,
      className: "login-modal",
      buttons: [
        { text: "登录", primary: true, keepOpen: true, action: submit },
        { text: "取消" },
      ],
    });
    if (available === "both") {
      tabUser.addEventListener("click", function () { tab = "user"; applyTab(); });
      tabKey.addEventListener("click", function () { tab = "key"; applyTab(); });
    }
    form.addEventListener("keydown", function (e) {
      if (e.key === "Enter") {
        e.preventDefault();
        submit(closeModal);
      }
    });
    applyTab();
  }

  function init() {
    bindToolbar();
    bindViewEvents();
    try { state.authToken = sessionStorage.getItem("flowEditorToken") || null; } catch (e) {}
    refreshWhoami(true);   // true = 在日志区报一下当前权限状态
    api("/api/projects").then(function (res) {
      if (!res.success || !res.projects.length) {
        setStatus("没有已注册的可视化项目", "error");
        return;
      }
      var sel = $("#sel-project");
      sel.innerHTML = "";
      res.projects.forEach(function (p) {
        var opt = document.createElement("option");
        opt.value = p; opt.textContent = p;
        sel.appendChild(opt);
      });
      var active = res.active_project;
      var initial = (active && res.projects.indexOf(active) >= 0) ? active : res.projects[0];
      selectProject(initial);
    }).catch(function (e) {
      setStatus("加载项目列表失败: " + e.message, "error");
    });
  }

  function bindToolbar() {
    var authBtn = $("#btn-auth");
    if (authBtn) authBtn.addEventListener("click", doLoginOrLogout);
    $("#sel-project").addEventListener("change", function (e) {
      var target = e.target.value, prev = state.project;
      guardUnsaved(function () { selectProject(target); },
                   function () { $("#sel-project").value = prev; });
    });
    $("#sel-flow").addEventListener("change", function (e) {
      var target = e.target.value, prev = state.flowId;
      guardUnsaved(function () { loadFlow(target); },
                   function () { if (prev) $("#sel-flow").value = prev; });
    });
    $("#btn-new-flow").addEventListener("click", createNewFlow);
    $("#btn-robots").addEventListener("click", openRobotsDialog);
    $("#btn-flow-enabled").addEventListener("click", toggleFlowEnabled);
    // 包一层：直接传 saveFlow 的话，click 事件对象会被当成 done 回调传进去
    $("#btn-save").addEventListener("click", function () { saveFlow(); });
    updateUnsavedUi();
    $("#btn-export").addEventListener("click", openFlowExport);
    $("#btn-validate").addEventListener("click", validateFlow);
    $("#btn-proposal").addEventListener("click", function () {
      var input = $("#proposal-file");
      if (input) input.click();
    });
    $("#proposal-file").addEventListener("change", function (e) {
      var file = e.target.files && e.target.files[0];
      e.target.value = "";
      if (file) loadProposalFile(file);
    });
    $("#btn-proposal-accept").addEventListener("click", acceptAllProposalOps);
    $("#btn-proposal-reject").addEventListener("click", function () { closeProposal(false); });
    $("#btn-proposal-fold").addEventListener("click", function () {
      var bar = $("#proposal-bar");
      if (!bar) return;
      var folded = bar.classList.toggle("folded");
      this.textContent = folded ? "展开" : "收起";
    });
    $("#tab-props").addEventListener("click", function () { setSideTab("props"); });
    $("#tab-assistant").addEventListener("click", function () { setSideTab("assistant"); });
    $("#btn-ask-graph").addEventListener("click", function () {
      sendAssistant("解释当前这张图在做什么。", { intent: "explain" });
    });
    $("#btn-ask-node").addEventListener("click", function () {
      if (!state.selectedNodeId) {
        log("先在画布上选中一个功能块", "failure");
        return;
      }
      sendAssistant("解释功能块 " + state.selectedNodeId + " 的参数和出口。", { intent: "explain" });
    });
    $("#btn-ask-error").addEventListener("click", function () {
      if (!state.lastCheckError) {
        log("还没有校验或演练的失败记录。先点校验或演练。", "failure");
        return;
      }
      sendAssistant("为什么这次校验或演练失败了？\n" + state.lastCheckError, { intent: "explain" });
    });
    $("#btn-assistant-send").addEventListener("click", function () {
      var input = $("#assistant-input");
      var text = (input.value || "").trim();
      if (!text) return;
      input.value = "";
      sendAssistant(text);
    });
    $("#btn-assistant-cancel").addEventListener("click", cancelAssistant);
    initAssistantSettings();
    refreshAssistantStatus();
    $("#btn-dryrun").addEventListener("click", doDryRun);
    $("#btn-poses").addEventListener("click", openPoseEditor);
    $("#btn-run-panel").addEventListener("click", openRunControl);
    $("#btn-console").addEventListener("click", function () {
      window.open("console.html", "main-console");
    });
    $("#btn-guide").addEventListener("click", function () { startGuide(false); });
    $("#btn-clear-log").addEventListener("click", function () { $("#log-body").innerHTML = ""; });
  }

  /**
   * 重新拉取节点 schema 并刷新界面。
   * navigate 的"目标点位"等下拉框的选项由后端按当前 robot_config.json 实时生成，
   * 所以改完点位要重新拉一次，否则新点位在下拉框里看不到。
   */
  function refreshNodeTypes() {
    return api(projectBase() + "/node-types").then(function (res) {
      if (!res.node_types) return;
      state.nodeTypes = res.node_types;
      renderPalette();
      renderInspector();   // 属性面板里已展开的下拉框要立刻用上新选项
    }).catch(function (e) {
      log("刷新节点选项失败: " + e.message, "failure");
    });
  }

  function selectProject(project) {
    state.project = project;
    state.graphsById = {};
    var projectSel = $("#sel-project");
    if (projectSel && projectSel.value !== project) projectSel.value = project;
    // 开发者只被授权部分项目，换到未授权的项目时保存等按钮要置灰
    applyPermissionsToUi();
    Promise.all([
      api(projectBase() + "/node-types"),
      api(projectBase() + "/flows"),
    ]).then(function (results) {
      var nodeTypesRes = results[0], flowsRes = results[1];
      state.nodeTypes = nodeTypesRes.node_types || {};
      renderPalette();

      var sel = $("#sel-flow");
      sel.innerHTML = "";
      state.exclusiveEnabled = !!flowsRes.exclusive_enabled;
      state.enabledById = {};
      state.roleById = {};
      var entries = (flowsRes.flows || []).map(function (item) {
        return (typeof item === "string") ? { id: item, enabled: false } : item;
      });
      var startId = "";
      entries.forEach(function (entry) {
        state.enabledById[entry.id] = !!entry.enabled;
        state.roleById[entry.id] = entry.role || "entry";
        var opt = document.createElement("option");
        opt.value = entry.id;
        sel.appendChild(opt);
        if (entry.enabled && !startId) startId = entry.id;
      });
      if (!startId && entries.length) startId = entries[0].id;
      if (startId) loadFlow(startId);
      else newEmptyGraph();
      refreshOtherGraphs();
      updateUnsavedUi();
      maybeAutoStartTour();
    }).catch(function (e) {
      setStatus("加载项目 '" + project + "' 失败: " + e.message, "error");
    });
  }

  function loadFlow(flowId) {
    if (!flowId) return;
    api(projectBase() + "/flows/" + encodeURIComponent(flowId)).then(function (res) {
      if (!res.success) {
        log("加载流程失败: " + res.message, "failure");
        return;
      }
      state.flowId = flowId;
      state.graph = normalizeGraph(res.graph);
      state.enabledById[flowId] = !!state.graph.enabled;
      forgetSelection();
      resetUndo();
      $("#sel-flow").value = flowId;
      markClean();
      renderCanvas();
      renderInspector();
      log("已加载流程 '" + flowId + "'（" + state.graph.nodes.length + " 个节点）", "info");
      refreshOtherGraphs();
      renderAssistantHistory();
    });
  }

  function normalizeGraph(graph) {
    // 先原样带上编辑器不直接编辑的顶层字段（id / name / description / role 等）。
    // 不带的话，凡在编辑器里保存过一次的流程图都会丢掉这些字段——子流程的
    // role 丢了会被后端当成可独立运行的入口，进而报"同时激活了多份流程"。
    var normalized = {};
    Object.keys(graph || {}).forEach(function (key) {
      if (key !== "nodes" && key !== "edges") normalized[key] = graph[key];
    });
    normalized.start = graph.start || null;
    normalized.enabled = !!graph.enabled;
    normalized.context_vars = graph.context_vars;
    normalized.nodes = (graph.nodes || []).map(function (n, i) {
      // 没有坐标的节点（比如手写/后端生成的流程 JSON 本来不含布局信息）按网格顺序
      // 摆开，避免全部叠在同一个像素点上，看起来像"一个节点都没有/拖不动"。
      var hasX = (typeof n.x === "number");
      var hasY = (typeof n.y === "number");
      return {
        id: n.id, type: n.type, label: n.label || n.id,
        params: n.params || {},
        x: hasX ? n.x : (60 + (i % 5) * 220),
        y: hasY ? n.y : (60 + Math.floor(i / 5) * 140),
      };
    });
    // core/flow_engine.py 的流程 JSON 规范里，边的分支字段名是 "when"
    // （见 FLOW_ENGINE_GUIDE.md），"default" 是普通边（无分支）；编辑器内部用
    // 更短的 "branch" 命名（null = 普通边），这里做双向映射，避免加载/保存时
    // 分支信息丢失导致流程图"看起来不对"。
    normalized.edges = (graph.edges || []).map(function (e, i) {
      var when = e.when;
      var branch = (when === undefined || when === null || when === "default") ? (e.branch || null) : when;
      return {
        id: e.id || ("e" + i), source: e.source, target: e.target,
        branch: branch,
      };
    });
    materializeParallelOnGraph(normalized);
    ensureLayout(normalized);
    return normalized;
  }

  // 流向存在图的 layout.direction 里（TB=上→下，LR=左→右），引擎不读它。
  // 旧图没有这个字段：加载时判断一次并留在内存里，下次保存一起写进去。只判断
  // 一次，否则拖几块节点方向就可能来回跳。
  // 按连线条数投票（每条看主要是横还是竖），不按位移累加：几条横向长跳会压过
  // 十几条竖向短连接，把一张竖着摆的图判成左→右。平票取上→下。
  function detectDirection(graph) {
    var byId = {};
    (graph.nodes || []).forEach(function (n) { byId[n.id] = n; });
    var horizontal = 0, vertical = 0;
    (graph.edges || []).forEach(function (e) {
      var a = byId[e.source], b = byId[e.target];
      if (!a || !b) return;
      var dx = Math.abs((b.x || 0) - (a.x || 0));
      var dy = Math.abs((b.y || 0) - (a.y || 0));
      if (dx > dy) horizontal += 1;
      else if (dy > dx) vertical += 1;
    });
    return horizontal > vertical ? "LR" : "TB";
  }

  function ensureLayout(graph) {
    if (!graph.layout || typeof graph.layout !== "object") graph.layout = {};
    if (graph.layout.direction !== "TB" && graph.layout.direction !== "LR") {
      graph.layout.direction = detectDirection(graph);
    }
  }

  function flowDirection() {
    return state.graph.layout && state.graph.layout.direction === "LR" ? "LR" : "TB";
  }

  function toggleDirection() {
    captureUndo();
    var next = flowDirection() === "TB" ? "LR" : "TB";
    state.graph.layout = Object.assign({}, state.graph.layout || {}, { direction: next });
    markDirty();
    renderCanvas();
    setStatus(next === "TB"
      ? "流向改为上→下：入口在块的上边，出口在下边。功能块位置没动，需要的话自己重新排一下，Ctrl+Z 可撤销"
      : "流向改为左→右：入口在块的左边，出口在右边。功能块位置没动，需要的话自己重新排一下，Ctrl+Z 可撤销");
  }

  function updateDirectionButton() {
    var btn = $("#btn-direction");
    if (!btn) return;
    var tb = flowDirection() === "TB";
    btn.textContent = tb ? "↓ 上→下" : "→ 左→右";
    btn.title = (tb ? "当前流向：上→下（上边进、下边出）" : "当前流向：左→右（左边进、右边出）") +
      "。点击切换，只改端口和连线的走向，不移动功能块；保存后随流程一起记下。";
  }

  function materializeParallelOnGraph(graph) {
    if (!graph || !graph.nodes) return;
    var nodeById = {};
    graph.nodes.forEach(function (n) { nodeById[n.id] = n; });
    graph.nodes.forEach(function (node) {
      if (node.type !== "parallel") return;
      node.params = node.params || {};
      var listed = Array.isArray(node.params.branches) ? node.params.branches : [];
      listed.forEach(function (tid) {
        if (!nodeById[tid]) return;
        var has = (graph.edges || []).some(function (e) {
          return e.source === node.id && e.target === tid;
        });
        if (!has) {
          graph.edges.push({
            id: "e_par_" + node.id + "_" + tid,
            source: node.id, target: tid, branch: "branch",
          });
        }
      });
      graph.edges = (graph.edges || []).filter(function (e) {
        if (e.source !== node.id) return true;
        return !!nodeById[e.target];
      });
      var ids = [];
      graph.edges.forEach(function (e) {
        if (e.source !== node.id) return;
        e.branch = "branch";
        if (ids.indexOf(e.target) < 0) ids.push(e.target);
      });
      node.params.branches = ids;
      delete node.params.join;
    });
  }

  function syncParallelBranches() {
    materializeParallelOnGraph(state.graph);
  }

  function newEmptyGraph() {
    state.flowId = null;
    state.graph = { start: null, enabled: false, layout: { direction: "TB" }, nodes: [], edges: [] };
    forgetSelection();
    resetUndo();
    renderCanvas();
    renderInspector();
    renderAssistantHistory();
  }

  function createNewFlow() {
    guardUnsaved(function () {
      var name = window.prompt("新流程 id（可用中文/英文/数字/下划线）:", "new_flow");
      if (!name) return;
      var opt = document.createElement("option");
      opt.value = name; opt.textContent = name;
      $("#sel-flow").appendChild(opt);
      $("#sel-flow").value = name;
      state.flowId = name;
      state.graph = { start: null, enabled: !state.exclusiveEnabled, layout: { direction: "TB" },
                      nodes: [], edges: [] };
      forgetSelection();
      state.enabledById[name] = !state.exclusiveEnabled;
      resetUndo();
      renderCanvas();
      renderInspector();
      renderAssistantHistory();
      markDirty();   // 新流程还没落盘，标成未保存
      log("已创建新流程 '" + name + "'，记得点保存。" +
          (state.exclusiveEnabled
            ? "展会项目新建图默认不激活，避免盖掉正在用的那份；要跑它请打开「激活」。"
            : "默认已激活。PROCESS_BEGINS 是否必须先发，看配置 flow_control.require_process_begins。"),
          "info");
    });
  }

  function toggleFlowEnabled() {
    if (!state.flowId) {
      log("请先选择或新建并保存一个流程", "failure");
      return;
    }
    var next = !(state.graph.enabled || state.enabledById[state.flowId]);
    api(projectBase() + "/flows/" + encodeURIComponent(state.flowId) + "/enabled", "POST", {
      enabled: next,
    }).then(function (res) {
      if (!res || !res.success) {
        log("切换激活失败: " + ((res && res.message) || "未知错误"), "failure");
        return;
      }
      state.graph.enabled = next;
      if (next && state.exclusiveEnabled) {
        Object.keys(state.enabledById).forEach(function (id) {
          state.enabledById[id] = false;
        });
        (res.disabled || []).forEach(function (id) { state.enabledById[id] = false; });
      }
      state.enabledById[state.flowId] = next;
      updateUnsavedUi();
      log(next
        ? ("已激活流程 '" + state.flowId + "'" + (state.exclusiveEnabled ? "（其它流程已关闭激活）" : ""))
        : ("已关闭 '" + state.flowId + "' 的激活，对应命令不会再跑这份图"),
        "success");
      setStatus(next ? ("已激活 " + state.flowId) : (state.flowId + " 未激活"), "ok");
    }).catch(function (e) {
      log("切换激活异常: " + e.message, "failure");
    });
  }

  // ── 4. 节点面板 ──────────────────────────────────────────────────────────

  function renderPalette() {
    var list = $("#palette-list");
    list.innerHTML = "";

    // 先按 scope 分成"通用 / 本项目专有"两大栏，栏内再按 category 分组。
    // 分栏是为了避免同名不同参的坑：不同项目对同一概念的参数可能完全不同
    // （KAIAO 的导航要选走廊中间点策略，WRC 的导航没有这些），混在一起容易用错。
    var projectName = "";
    var groups = { generic: {}, project: {} };
    Object.keys(state.nodeTypes).forEach(function (type) {
      var schema = state.nodeTypes[type];
      var bucket = schema.scope === "project" ? "project" : "generic";
      if (schema.scope === "project" && schema.project) projectName = schema.project;
      var cat = schema.category || "其它";
      if (!groups[bucket][cat]) groups[bucket][cat] = [];
      groups[bucket][cat].push(type);
    });

    [
      { key: "project", title: projectName ? projectName + " 专有" : "本项目专有",
        note: "参数按本项目定制，换项目不通用" },
      { key: "generic", title: "通用节点",
        note: "所有项目一致，可放心复用" }
    ].forEach(function (section) {
      var cats = Object.keys(groups[section.key]);
      if (!cats.length) return;

      var head = document.createElement("div");
      head.className = "palette-scope palette-scope-" + section.key;
      head.innerHTML = "<span class='palette-scope-title'></span>";
      var titleEl = head.querySelector(".palette-scope-title");
      titleEl.textContent = section.title;
      bindTip(titleEl, section.note);
      list.appendChild(head);

      cats.sort().forEach(function (cat) {
        var color = categoryColor(cat);
        var catEl = document.createElement("div");
        catEl.className = "palette-category";
        catEl.textContent = cat;
        catEl.style.setProperty("--cat-color", color);
        list.appendChild(catEl);

        groups[section.key][cat].forEach(function (type) {
          var schema = state.nodeTypes[type];
          var item = document.createElement("div");
          item.className = "palette-item";
          var nameEl = document.createElement("span");
          nameEl.className = "item-label";
          nameEl.textContent = schema.label || type;
          var typeEl = document.createElement("span");
          typeEl.className = "type-name";
          typeEl.textContent = type;
          item.appendChild(nameEl);
          item.appendChild(typeEl);
          item.title = (schema.label || type) + "（" + type + "）" +
                       (schema.scope === "project"
                         ? "\n仅 " + (schema.project || "本项目") + " 可用"
                         : "\n所有项目通用");
          item.style.setProperty("--cat-color", color);
          item.draggable = true;
          var dragged = false;
          item.addEventListener("dragstart", function (e) {
            dragged = true;
            e.dataTransfer.setData("text/plain", type);
          });
          item.addEventListener("dragend", function () {
            setTimeout(function () { dragged = false; }, 0);
          });
          item.addEventListener("click", function () {
            if (dragged) return;
            addNode(type, 120 + Math.random() * 200, 120 + Math.random() * 200);
          });
          list.appendChild(item);
        });
      });
    });
  }

  // ── 画布缩放与面板折叠（不同分辨率适配）────────────────────────────────
  //
  // 外壳 UI（工具栏/两侧栏/日志）已由 CSS 按视口尺寸缩放，见 style.css 顶部。
  // 画布内容不跟着屏幕变——节点 x/y 是存进流程 JSON 的图坐标，若随屏幕缩放，
  // 同一张图在不同机器上排布观感会不一致——改由这里的 zoom 手动控制。

  var ZOOM_MIN = 0.3, ZOOM_MAX = 2.5;

  function applyZoom(z, anchorClient) {
    var wrapper = $("#canvas-wrapper");
    var old = state.zoom;
    z = Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, z));
    if (Math.abs(z - old) < 1e-4) return;

    // 以鼠标位置（或视口中心）为锚点缩放，否则放大时内容会往左上角跑
    var rect = wrapper.getBoundingClientRect();
    var ax = anchorClient ? anchorClient.x - rect.left : wrapper.clientWidth / 2;
    var ay = anchorClient ? anchorClient.y - rect.top : wrapper.clientHeight / 2;
    var gx = (wrapper.scrollLeft + ax) / old;
    var gy = (wrapper.scrollTop + ay) / old;

    state.zoom = z;
    wrapper.style.setProperty("--zoom", z);
    var lvl = $("#zoom-level");
    if (lvl) lvl.textContent = Math.round(z * 100) + "%";

    wrapper.scrollLeft = gx * z - ax;
    wrapper.scrollTop = gy * z - ay;
  }

  /** 缩放到刚好装下整张图（留一点边距），空图则回到 100% */
  function zoomToFit() {
    var wrapper = $("#canvas-wrapper");
    var nodes = state.graph.nodes || [];
    if (!nodes.length) { applyZoom(1); return; }

    var maxX = 0, maxY = 0;
    nodes.forEach(function (n) {
      var box = nodeBox(n.id) || { w: 170, h: 62 };
      maxX = Math.max(maxX, (n.x || 0) + box.w);
      maxY = Math.max(maxY, (n.y || 0) + box.h);
    });
    // 外侧的回流通道也算进来，否则「适应」后最右边那几条线在视野外
    if (state.routeExtent) {
      maxX = Math.max(maxX, state.routeExtent.x + 10);
      maxY = Math.max(maxY, state.routeExtent.y + 10);
    }
    var pad = 40;
    var z = Math.min(
      (wrapper.clientWidth - pad) / Math.max(maxX, 1),
      (wrapper.clientHeight - pad) / Math.max(maxY, 1)
    );
    applyZoom(Math.min(z, 1));      // 只缩不放，图小的时候没必要放大
    wrapper.scrollLeft = 0; wrapper.scrollTop = 0;
  }

  function togglePanel(panelSel, restoreId, restoreLabel, onRestoreClick) {
    var panel = $(panelSel);
    var collapsed = panel.classList.toggle("collapsed");
    var existing = document.getElementById(restoreId);
    if (existing) existing.remove();
    if (collapsed) {
      var btn = document.createElement("button");
      btn.id = restoreId;
      btn.className = "panel-restore";
      btn.textContent = restoreLabel;
      btn.title = "展开面板";
      btn.addEventListener("click", onRestoreClick);
      $("#main").appendChild(btn);
    }
  }

  function edgeIdFromTarget(el) {
    if (!el || !el.closest) return null;
    var path = el.closest("#edge-layer path");
    return path ? path.getAttribute("data-edge-id") : null;
  }

  function clientToGraph(e) {
    var wrapper = $("#canvas-wrapper");
    var rect = wrapper.getBoundingClientRect();
    var zoom = state.zoom || 1;
    return {
      x: (e.clientX - rect.left + wrapper.scrollLeft) / zoom,
      y: (e.clientY - rect.top + wrapper.scrollTop) / zoom,
    };
  }

  function updateMarqueeEl() {
    var layer = $("#node-layer");
    if (!layer || !marqueeState) return;
    var el = document.getElementById("select-rect");
    if (!el) {
      el = document.createElement("div");
      el.id = "select-rect";
      layer.appendChild(el);
    }
    var x = Math.min(marqueeState.x0, marqueeState.x1);
    var y = Math.min(marqueeState.y0, marqueeState.y1);
    el.style.left = x + "px";
    el.style.top = y + "px";
    el.style.width = Math.abs(marqueeState.x1 - marqueeState.x0) + "px";
    el.style.height = Math.abs(marqueeState.y1 - marqueeState.y0) + "px";
  }

  function boxesOverlap(a, b) {
    return a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
  }

  // 空白处拖出矩形：碰到的功能块一起选中。连线只在两端都在框里时选中，
  // 这样复制不会带上指向框外旧块的线。
  function finishMarquee() {
    if (!marqueeState) return;
    var m = marqueeState;
    marqueeState = null;
    var el = document.getElementById("select-rect");
    if (el) el.remove();
    if (!m.moved) {
      // 按在连线上没拖开：仍是点选这条线。按在空白处没拖开：取消选择。
      if (m.edgeId) selectEdge(m.edgeId);
      else clearSelection();
      return;
    }
    // 松手时指针往往还压在某条连线上，紧接着的 click 会把刚框好的一组换成那一条线。
    marqueeClickBlock = Date.now() + 400;
    var box = {
      x: Math.min(m.x0, m.x1),
      y: Math.min(m.y0, m.y1),
      w: Math.abs(m.x1 - m.x0),
      h: Math.abs(m.y1 - m.y0),
    };
    var nodeIds = [];
    (state.graph.nodes || []).forEach(function (n) {
      var nb = nodeBox(n.id);
      if (nb && boxesOverlap(nb, box)) nodeIds.push(n.id);
    });
    if (!nodeIds.length) {
      clearSelection();
      setStatus("框内没有功能块");
      return;
    }
    var set = {};
    nodeIds.forEach(function (id) { set[id] = true; });
    var edgeIds = [];
    (state.graph.edges || []).forEach(function (e) {
      if (set[e.source] && set[e.target]) edgeIds.push(e.id);
    });
    selectGroup(nodeIds, edgeIds);
    setStatus("已框选 " + nodeIds.length + " 个功能块、" + edgeIds.length +
      " 条连线。拖其中一块可整组移动，Ctrl+C 复制，Ctrl+V 粘贴");
  }

  function bindViewEvents() {
    var wrapper = $("#canvas-wrapper");
    wrapper.style.setProperty("--zoom", state.zoom);

    $("#btn-zoom-in").addEventListener("click", function () { applyZoom(state.zoom * 1.2); });
    $("#btn-zoom-out").addEventListener("click", function () { applyZoom(state.zoom / 1.2); });
    $("#btn-zoom-fit").addEventListener("click", zoomToFit);
    $("#btn-direction").addEventListener("click", toggleDirection);

    // 画布拖放必须绑一次。renderPalette 在换项目/改点位时会反复调用，
    // 若把 drop 写在那里，每刷新一次就多一个监听，拖一块会叠出好几块。
    wrapper.addEventListener("mousedown", function (e) {
      if (e.button !== 0 || connectState) return;
      if (e.target.closest && e.target.closest(".flow-node")) return;
      var edgeId = edgeIdFromTarget(e.target);
      var onBlank = e.target === wrapper || e.target.id === "node-layer" ||
        e.target.id === "edge-layer" || e.target.id === "edge-highlight" ||
        e.target.id === "canvas-sizer";
      if (!onBlank && !edgeId) return;
      var p = clientToGraph(e);
      var active = document.activeElement;
      if (active && active.blur) {
        var tag = (active.tagName || "").toLowerCase();
        if (tag === "input" || tag === "textarea" || tag === "select" || active.isContentEditable) {
          active.blur();
        }
      }
      marqueeState = {
        x0: p.x, y0: p.y, x1: p.x, y1: p.y, moved: false,
        sx: e.clientX, sy: e.clientY, edgeId: edgeId,
      };
      e.preventDefault();
    });
    wrapper.addEventListener("dragover", function (e) { e.preventDefault(); });
    wrapper.addEventListener("drop", function (e) {
      e.preventDefault();
      var type = e.dataTransfer.getData("text/plain");
      if (!type) return;
      var rect = wrapper.getBoundingClientRect();
      var x = (e.clientX - rect.left + wrapper.scrollLeft) / state.zoom;
      var y = (e.clientY - rect.top + wrapper.scrollTop) / state.zoom;
      addNode(type, e.altKey ? x : snapToGrid(x), e.altKey ? y : snapToGrid(y));
    });

    // Ctrl/⌘ + 滚轮缩放；不按修饰键时保持正常滚动
    wrapper.addEventListener("wheel", function (e) {
      if (!e.ctrlKey && !e.metaKey) return;
      e.preventDefault();
      applyZoom(state.zoom * (e.deltaY < 0 ? 1.12 : 1 / 1.12),
                { x: e.clientX, y: e.clientY });
    }, { passive: false });

    // 折叠/展开是同一个 toggle，展开按钮点完自己就消失了
    var togglePalette = function () {
      togglePanel("#palette", "restore-palette", "»", togglePalette);
    };
    var toggleInspector = function () {
      togglePanel("#inspector", "restore-inspector", "«", toggleInspector);
    };
    $("#btn-collapse-palette").addEventListener("click", togglePalette);
    $("#btn-collapse-inspector").addEventListener("click", toggleInspector);
  }

  function addNode(type, x, y) {
    var id = type + "_" + (state.nextIdCounter++);
    while (findNode(id)) { id = type + "_" + (state.nextIdCounter++); }
    var schema = state.nodeTypes[type] || { fields: [] };
    var params = {};
    (schema.fields || []).forEach(function (f) {
      if (f.default !== undefined) params[f.name] = f.default;
    });
    captureUndo();
    state.graph.nodes.push({ id: id, type: type, label: schema.label || type, params: params, x: x, y: y });
    if (!state.graph.start) state.graph.start = id;
    markDirty();
    renderCanvas();
    selectNode(id);
  }

  function findNode(id) {
    for (var i = 0; i < state.graph.nodes.length; i++) {
      if (state.graph.nodes[i].id === id) return state.graph.nodes[i];
    }
    return null;
  }

  function renameNodeId(node, raw) {
    var prev = node.id;
    var next = String(raw == null ? "" : raw).trim();
    if (next === prev) return;
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(next)) {
      setStatus("id 只能用字母、数字和下划线，且不能以数字开头");
      return;
    }
    if (findNode(next)) {
      setStatus("已有同名 id：" + next);
      return;
    }
    captureUndo();
    node.id = next;
    if (state.graph.start === prev) state.graph.start = next;
    (state.graph.edges || []).forEach(function (e) {
      if (e.source === prev) e.source = next;
      if (e.target === prev) e.target = next;
    });
    if (state.selectedNodeId === prev) state.selectedNodeId = next;
    state.selectedNodeIds = (state.selectedNodeIds || []).map(function (id) {
      return id === prev ? next : id;
    });
    syncParallelBranches();
    markDirty();
    renderCanvas();
  }

  function deleteNode(id) {
    captureUndo();
    state.graph.nodes = state.graph.nodes.filter(function (n) { return n.id !== id; });
    state.graph.edges = state.graph.edges.filter(function (e) { return e.source !== id && e.target !== id; });
    if (state.graph.start === id) state.graph.start = state.graph.nodes.length ? state.graph.nodes[0].id : null;
    state.selectedNodeIds = (state.selectedNodeIds || []).filter(function (nid) { return nid !== id; });
    state.selectedEdgeIds = (state.selectedEdgeIds || []).filter(function (eid) {
      var edge = findEdge(eid);
      return edge && edge.source !== id && edge.target !== id;
    });
    if (state.selectedNodeId === id) state.selectedNodeId = null;
    syncParallelBranches();
    markDirty();
    renderCanvas();
    renderInspector();
  }

  // ── 复制 / 粘贴功能块（Ctrl+C、Ctrl+V、Ctrl+D）──────────────────────────
  // 剪贴板是模块内变量，不走系统剪贴板：参数里常有多行 JSON，经系统剪贴板要处理
  // 读写权限和解析失败，而画布内复制本来也不需要跨标签页。
  // 只选中一块时只复制这一块，连线不带走。框选多块时，两端都在框里的连线一起复制，
  // 粘贴时换成新的节点 id，支路条件（branch）保留。
  var nodeClipboard = null;     // { nodes: [...], edges: [...] }
  var pasteSerial = 0;          // 连续粘贴同一份时逐次错开，不叠在一起
  var PASTE_OFFSET = 32;

  function selectionNodeIds() {
    var ids = [];
    (state.selectedNodeIds || []).forEach(function (id) {
      if (findNode(id) && ids.indexOf(id) < 0) ids.push(id);
    });
    if (!ids.length && state.selectedNodeId && findNode(state.selectedNodeId)) {
      ids.push(state.selectedNodeId);
    }
    return ids;
  }

  function allocNodeId(type) {
    var id = type + "_" + (state.nextIdCounter++);
    while (findNode(id)) id = type + "_" + (state.nextIdCounter++);
    return id;
  }

  function allocEdgeId() {
    var id = "e_" + (state.nextIdCounter++);
    while (findEdge(id)) id = "e_" + (state.nextIdCounter++);
    return id;
  }

  function buildSelectionClipboard() {
    var ids = selectionNodeIds();
    if (!ids.length) return null;
    var set = {};
    ids.forEach(function (id) { set[id] = true; });
    var nodes = [];
    ids.forEach(function (id) {
      var n = findNode(id);
      if (n) nodes.push(JSON.parse(JSON.stringify(n)));
    });
    if (!nodes.length) return null;
    var edges = [];
    // 只复制一块时不带走连线，和原来的单块复制一致。
    if (nodes.length > 1) {
      (state.graph.edges || []).forEach(function (e) {
        if (set[e.source] && set[e.target]) edges.push(JSON.parse(JSON.stringify(e)));
      });
    }
    return { nodes: nodes, edges: edges };
  }

  function parallelBranchesKept(params, idMap, single) {
    if (!params) return;
    if (single) {
      delete params.branches;
      return;
    }
    var branches = params.branches;
    if (typeof branches === "string") {
      try { branches = JSON.parse(branches); } catch (err) { branches = []; }
    }
    if (!Array.isArray(branches)) branches = [];
    var kept = [];
    branches.forEach(function (tid) {
      if (idMap[tid] && kept.indexOf(idMap[tid]) < 0) kept.push(idMap[tid]);
    });
    params.branches = kept;
  }

  function insertClipboard(pack, dx, dy) {
    if (!pack || !pack.nodes || !pack.nodes.length) return;
    captureUndo();
    var single = pack.nodes.length === 1;
    var idMap = {};
    pack.nodes.forEach(function (src) {
      idMap[src.id] = allocNodeId(src.type || "node");
    });
    var newIds = [];
    pack.nodes.forEach(function (src) {
      var copy = JSON.parse(JSON.stringify(src));
      copy.id = idMap[src.id];
      copy.x = (Number(src.x) || 0) + dx;
      copy.y = (Number(src.y) || 0) + dy;
      if (copy.type === "parallel") {
        copy.params = copy.params || {};
        parallelBranchesKept(copy.params, idMap, single);
      }
      state.graph.nodes.push(copy);
      newIds.push(copy.id);
    });
    var newEdgeIds = [];
    (pack.edges || []).forEach(function (e) {
      if (!idMap[e.source] || !idMap[e.target]) return;
      var edge = {
        id: allocEdgeId(),
        source: idMap[e.source],
        target: idMap[e.target],
      };
      if (e.branch) edge.branch = e.branch;
      state.graph.edges.push(edge);
      newEdgeIds.push(edge.id);
    });
    if (!state.graph.start && newIds.length) state.graph.start = newIds[0];
    syncParallelBranches();
    if (!single) {
      var idSet = {};
      newIds.forEach(function (id) { idSet[id] = true; });
      newEdgeIds = [];
      (state.graph.edges || []).forEach(function (e) {
        if (idSet[e.source] && idSet[e.target]) newEdgeIds.push(e.id);
      });
    }
    markDirty();
    renderCanvas();
    selectGroup(newIds, newEdgeIds);
    if (single) {
      var one = findNode(newIds[0]);
      setStatus("已粘贴「" + ((one && one.label) || newIds[0]) + "」。连线需要自己拉，参数已带过来");
    } else {
      setStatus("已粘贴 " + newIds.length + " 个功能块和 " + newEdgeIds.length + " 条连线。拖其中一块可整组移动");
    }
  }

  function copySelectedNode() {
    var pack = buildSelectionClipboard();
    if (!pack) {
      setStatus("先点中功能块，或在空白处拖出矩形框选，再按 Ctrl+C");
      return;
    }
    nodeClipboard = pack;
    pasteSerial = 0;
    if (pack.nodes.length === 1) {
      var node = pack.nodes[0];
      setStatus("已复制「" + (node.label || node.id) + "」，按 Ctrl+V 粘贴");
    } else {
      setStatus("已复制 " + pack.nodes.length + " 个功能块和 " + pack.edges.length + " 条连线，按 Ctrl+V 粘贴");
    }
  }

  function pasteNode() {
    var pack = nodeClipboard;
    if (pack && !pack.nodes && pack.type) pack = { nodes: [pack], edges: [] };
    if (!pack || !pack.nodes || !pack.nodes.length) {
      setStatus("剪贴板是空的：先点中功能块或框选，再按 Ctrl+C");
      return;
    }
    pasteSerial += 1;
    var d = PASTE_OFFSET * pasteSerial;
    insertClipboard(pack, d, d);
  }

  function duplicateSelectedNode() {
    var pack = buildSelectionClipboard();
    if (!pack) {
      setStatus("先点中功能块，或在空白处拖出矩形框选，再按 Ctrl+D");
      return;
    }
    insertClipboard(pack, PASTE_OFFSET, PASTE_OFFSET);
  }

  function deleteSelected() {
    if (state.selectedEdgeId && !selectionNodeIds().length) {
      deleteEdge(state.selectedEdgeId);
      return;
    }
    var ids = selectionNodeIds();
    if (!ids.length) return;
    if (ids.length === 1) {
      deleteNode(ids[0]);
      return;
    }
    captureUndo();
    var set = {};
    ids.forEach(function (id) { set[id] = true; });
    state.graph.nodes = state.graph.nodes.filter(function (n) { return !set[n.id]; });
    state.graph.edges = state.graph.edges.filter(function (e) {
      return !set[e.source] && !set[e.target];
    });
    if (set[state.graph.start]) {
      state.graph.start = state.graph.nodes.length ? state.graph.nodes[0].id : null;
    }
    forgetSelection();
    syncParallelBranches();
    markDirty();
    renderCanvas();
    renderInspector();
    setStatus("已删除 " + ids.length + " 个功能块");
  }

  // ── 5. 画布渲染 ──────────────────────────────────────────────────────────

  // 画布默认 3000×2000。节点拖出这个范围（或手写 JSON 把 x 摆到 3000 以外）时，
  // 节点层 overflow 可见所以块还在，但 SVG 连线会被裁掉——看起来像「线消失了」。
  // 按节点包围盒把画布撑开，两边留空方便继续往外拖。
  var CANVAS_MIN_W = 3000, CANVAS_MIN_H = 2000, CANVAS_PAD = 480;
  // 吸附网格。画布背景的网格点用同一个间距（style.css 的 --grid），改一处要改两处。
  var GRID = 20;

  function snapToGrid(v) {
    return Math.round((Number(v) || 0) / GRID) * GRID;
  }

  function viewGraph() {
    if (state.proposal && state.proposal.previewGraph) return state.proposal.previewGraph;
    return state.graph;
  }

  function syncCanvasSize() {
    var maxX = CANVAS_MIN_W, maxY = CANVAS_MIN_H;
    (viewGraph().nodes || []).forEach(function (n) {
      maxX = Math.max(maxX, (n.x || 0) + 240 + CANVAS_PAD);
      maxY = Math.max(maxY, (n.y || 0) + 140 + CANVAS_PAD);
    });
    if (state.routeExtent) {
      maxX = Math.max(maxX, state.routeExtent.x + CANVAS_PAD);
      maxY = Math.max(maxY, state.routeExtent.y + CANVAS_PAD);
    }
    var wrapper = $("#canvas-wrapper");
    if (!wrapper) return;
    wrapper.style.setProperty("--canvas-w", maxX + "px");
    wrapper.style.setProperty("--canvas-h", maxY + "px");
    var svg = $("#edge-layer");
    if (svg) {
      svg.setAttribute("width", String(maxX));
      svg.setAttribute("height", String(maxY));
    }
    var highlight = $("#edge-highlight");
    if (highlight) {
      highlight.setAttribute("width", String(maxX));
      highlight.setAttribute("height", String(maxY));
    }
  }

  function renderCanvas() {
    var nodeLayer = $("#node-layer");
    nodeLayer.innerHTML = "";
    var wrapper = $("#canvas-wrapper");
    if (wrapper) {
      wrapper.classList.toggle("dir-tb", flowDirection() === "TB");
      wrapper.classList.toggle("dir-lr", flowDirection() === "LR");
      wrapper.classList.toggle("proposal-open", !!(state.proposal && state.proposal.previewGraph));
    }
    updateDirectionButton();

    var neighbors = focusNeighbors();
    viewGraph().nodes.forEach(function (node) {
      var el = renderNodeEl(node);
      if (neighbors[node.id]) el.classList.add("node-neighbor");
      nodeLayer.appendChild(el);
    });

    syncCanvasSize();
    renderEdges();
  }

  function nodeSchema(node) {
    return state.nodeTypes[node.type] || { label: node.type, outputs: ["out"], fields: [] };
  }

  function renderNodeEl(node) {
    var schema = nodeSchema(node);
    var el = document.createElement("div");
    el.className = "flow-node" + (isNodeSelected(node.id) ? " selected" : "");
    if (node._runStatus) el.className += " status-" + node._runStatus;
    var proposalMark = state.proposal && state.proposal.marks && state.proposal.marks[node.id];
    if (proposalMark) el.className += " proposal-" + proposalMark;
    if (reviewItemsFor(node.id).length) el.className += " needs-review";
    el.style.left = node.x + "px";
    el.style.top = node.y + "px";
    // 分类色以 CSS 变量下发，具体画成左侧色条还是标题文字颜色由 style.css 决定
    el.style.setProperty("--cat-color", nodeColor(node));
    el.dataset.nodeId = node.id;

    var typeEl = document.createElement("div");
    typeEl.className = "node-type";
    typeEl.textContent = node.type + (state.graph.start === node.id ? "  ★ 起点" : "");
    el.appendChild(typeEl);

    var labelEl = document.createElement("div");
    labelEl.className = "node-label";
    labelEl.textContent = node.label || node.id;
    el.appendChild(labelEl);

    var inPort = document.createElement("div");
    inPort.className = "node-port port-in";
    inPort.addEventListener("mouseup", function (e) {
      e.stopPropagation();
      if (connectState) finishConnect(node.id);
    });
    el.appendChild(inPort);

    // 显式给空数组表示终点（如「流程失败」），不画出口，也就拉不出线；
    // 没写 outputs 的旧 schema 仍给一个默认出口。
    var outputs = Array.isArray(schema.outputs) ? schema.outputs : ["out"];
    if (node.type === "parallel") outputs = ["default"];
    outputs.forEach(function (branch, idx) {
      var outPort = document.createElement("div");
      var branchClass = "single";
      if (node.type === "parallel") branchClass = "branch-parallel";
      else if (branch === "true" || branch === "success") branchClass = "branch-true";
      else if (branch === "false" || branch === "failure") branchClass = "branch-false";
      outPort.className = "node-port port-out " + branchClass;
      // 上→下时出口沿底边排开，左→右时沿右边排开；位置与 portRatio 一致，连线才能接上
      var ratio = (portRatio(idx, outputs.length) * 100) + "%";
      if (flowDirection() === "TB") outPort.style.left = ratio;
      else outPort.style.top = ratio;
      if (outputs.length > 1) {
        var lab = document.createElement("span");
        lab.className = "port-label";
        lab.textContent = branch;
        outPort.appendChild(lab);
      }
      outPort.title = node.type === "parallel" ? "拉出并行支路（可拉多条）" : branch;
      outPort.addEventListener("mousedown", function (e) {
        e.stopPropagation();
        startConnect(node.id, branch === "out" ? null : branch);
      });
      el.appendChild(outPort);
    });

    el.addEventListener("mousedown", function (e) {
      if (e.target.classList && e.target.classList.contains("node-port")) return;
      e.stopPropagation();
      // 已经框选了多块时，按住其中一块拖动，整组一起移动，连线跟着走。
      // 单击不拆组，否则刚框好就去点一下，Ctrl+C 就只剩这一块、连线也不带了。
      var group = selectionNodeIds();
      var movingGroup = group.length > 1 && group.indexOf(node.id) >= 0;
      if (!movingGroup) selectNode(node.id);
      var origins = [];
      (movingGroup ? group : [node.id]).forEach(function (id) {
        var n = findNode(id);
        if (!n) return;
        origins.push({ id: id, x: Number(n.x) || 0, y: Number(n.y) || 0 });
      });
      dragState = {
        id: node.id,
        startX: e.clientX, startY: e.clientY,
        origins: origins,
        keepGroup: movingGroup,
        moved: false,
      };
      e.preventDefault();
    });
    el.addEventListener("dblclick", function (e) {
      if (e.target.classList && e.target.classList.contains("node-port")) return;
      e.stopPropagation();
      selectNode(node.id);
    });

    return el;
  }

  var SVG_NS = "http://www.w3.org/2000/svg";

  // 箭头是 <marker> 定义的，marker 不会继承引用它的连线颜色，所以按分支各定义一个。
  var ARROW_MARKERS = [
    { id: "arrow-default", cls: "" },
    { id: "arrow-true", cls: "branch-true" },
    { id: "arrow-false", cls: "branch-false" },
    { id: "arrow-parallel", cls: "branch-parallel" },
    { id: "arrow-selected", cls: "edge-selected" },
  ];

  function edgeArrowDefs() {
    var defs = document.createElementNS(SVG_NS, "defs");
    ARROW_MARKERS.forEach(function (m) {
      var marker = document.createElementNS(SVG_NS, "marker");
      marker.setAttribute("id", m.id);
      marker.setAttribute("viewBox", "0 0 10 10");
      // refX=9 让箭头尖端（而不是尾部）落在连线终点上，正好抵住目标节点的入端口
      marker.setAttribute("refX", "9");
      marker.setAttribute("refY", "5");
      marker.setAttribute("markerWidth", "6");
      marker.setAttribute("markerHeight", "6");
      // 跟随连线末端切线方向旋转，曲线从哪个角度进来箭头就朝哪个方向
      marker.setAttribute("orient", "auto-start-reverse");
      var tip = document.createElementNS(SVG_NS, "path");
      tip.setAttribute("d", "M 0 0 L 10 5 L 0 10 z");
      if (m.cls) tip.setAttribute("class", m.cls);
      marker.appendChild(tip);
      defs.appendChild(marker);
    });
    return defs;
  }

  function renderEdges() {
    var svg = $("#edge-layer");
    svg.innerHTML = "";
    svg.appendChild(edgeArrowDefs());
    var ctx = routeContext();
    var focus = focusNodeSet();
    svg.classList.toggle("has-focus", !!focus);
    viewGraph().edges.forEach(function (edge) {
      var path = edgePathEl(edge, ctx, focus);
      if (path) svg.appendChild(path);
    });
    parallelBranchLinks().forEach(function (link) {
      var path = edgePathEl(link, ctx, focus);
      if (path) svg.appendChild(path);
    });
    // 回流通道可能伸到节点包围盒之外，画布要跟着撑开，否则那段线被 SVG 裁掉
    var changed = !state.routeExtent ||
      ctx.extent.x !== state.routeExtent.x || ctx.extent.y !== state.routeExtent.y;
    state.routeExtent = ctx.extent;
    if (changed) syncCanvasSize();
    renderSelectedEdgeOverlay();
  }

  // 选中功能块时，只突出和它们相连的线，其余变淡。选中的是连线时不做。
  function focusNodeSet() {
    if (state.selectedEdgeId) return null;
    var ids = selectionNodeIds();
    if (!ids.length) return null;
    var set = {};
    ids.forEach(function (id) { set[id] = true; });
    return set;
  }

  function focusNeighbors() {
    var focus = focusNodeSet();
    var out = {};
    if (!focus) return out;
    (viewGraph().edges || []).forEach(function (e) {
      if (focus[e.source] && !focus[e.target]) out[e.target] = true;
      if (focus[e.target] && !focus[e.source]) out[e.source] = true;
    });
    return out;
  }

  // 节点层盖在连线层上，选中的线如果中段穿过功能块，只改颜色仍然看不见。
  // 这里按同一条路径再画到节点上面：外圈淡色，中间实线。
  function renderSelectedEdgeOverlay() {
    var overlay = $("#edge-highlight");
    if (!overlay) return;
    overlay.innerHTML = "";
    if (typeof CSS === "undefined" || !CSS.escape) return;
    var layer = $("#edge-layer");
    if (!layer) return;
    selectedEdgeIdList().forEach(function (edgeId) {
      var src = layer.querySelector(
        'path.edge-draw[data-edge-id="' + CSS.escape(edgeId) + '"]'
      );
      if (!src) return;
      ["edge-halo", "edge-selected"].forEach(function (cls) {
        var path = document.createElementNS(SVG_NS, "path");
        path.setAttribute("d", src.getAttribute("d"));
        path.setAttribute("class", cls);
        if (cls === "edge-selected") {
          path.setAttribute("marker-end", src.getAttribute("marker-end") || "");
        }
        overlay.appendChild(path);
      });
    });
  }

  // parallel 节点的分支不是用边表达的，而是写在 params.branches（节点 id 数组）里
  // ——引擎按这串 id 各开一条并发子链路。画布上如果什么都不画，就会出现
  // "并行起点孤零零、看不出它带起了哪几条分支"的情况，所以这里按 branches
  // 生成一批"虚拟连线"补画出来（虚线 + 独立配色，与真实边区分）。
  function parallelBranchLinks() {
    var links = [];
    var covered = {};
    var shown = viewGraph();
    (shown.edges || []).forEach(function (e) {
      if (e.branch === "branch") covered[e.source + "->" + e.target] = true;
    });
    (shown.nodes || []).forEach(function (node) {
      if (node.type !== "parallel") return;
      var branches = node.params ? node.params.branches : null;
      if (typeof branches === "string") {
        try { branches = JSON.parse(branches); } catch (e) { return; }
      }
      if (!branches || !branches.length) return;
      var valid = branches.filter(function (b) {
        return (shown.nodes || []).some(function (n) { return n.id === b; });
      });
      valid.forEach(function (targetId, i) {
        if (covered[node.id + "->" + targetId]) return;
        links.push({
          id: "parallel:" + node.id + ":" + targetId,
          source: node.id, target: targetId,
          index: i, total: valid.length, virtual: true,
        });
      });
    });
    return links;
  }

  // 节点宽高由内容（标签长短）决定，不是固定值，所以连线端点必须按渲染后的真实
  // 尺寸算。否则长标签节点的出线会从节点内部冒出来、甚至整条线被节点盖住
  // （node-layer 叠在 edge-layer 之上）。renderCanvas 先画节点再画边，这里能读到尺寸。
  function nodeBox(id) {
    var node = findNode(id);
    if (!node) return null;
    var el = document.querySelector('.flow-node[data-node-id="' + id + '"]');
    return {
      x: node.x, y: node.y,
      w: el ? el.offsetWidth : 170,
      h: el ? el.offsetHeight : 62,
    };
  }

  // ── 直角连线路由 ────────────────────────────────────────────────────────
  // 统一在「上→下」坐标系里算：左→右的图先把 x/y 对调，算完再调回来，
  // 两种流向共用一套规则。
  //   - 目标在下游：从目标顶边进，依次试直连 / 中间拐 / 靠起点拐 / 靠终点拐 /
  //     从挡路的块旁边绕，取第一条不穿过其他功能块的；
  //   - 目标和起点大致同一行：从目标朝向起点的那一侧进；
  //   - 目标在上游（回流）：绕到整张图外侧的通道走，画成虚线。每条回流占一条
  //     通道，纵向不重叠的回流共用同一条，避免外侧铺出一排平行线。
  var ROUTE_GAP = 18;     // 出口直出、入口前直进的长度
  var ROUTE_PAD = 6;      // 判断穿块时把功能块向外扩的余量
  var LANE_GAP = 14;      // 外侧通道之间的间距
  var CORNER = 8;         // 折角圆角半径
  var ARROW_GAP = 6;      // 终点离功能块边缘留给箭头的距离

  function cssEscape(s) {
    if (typeof CSS !== "undefined" && CSS.escape) return CSS.escape(String(s));
    return String(s).replace(/["\\]/g, "\\$&");
  }

  function portRatio(idx, count) {
    return (idx + 0.5) / Math.max(count, 1);
  }

  function routeContext() {
    var dir = flowDirection();
    var boxes = {};
    var canon = [];
    var minX = Infinity, maxX = -Infinity;
    viewGraph().nodes.forEach(function (n) {
      var b = nodeBox(n.id);
      if (!b) return;
      boxes[n.id] = b;
      var c = canonBox(dir, b);
      canon.push(c);
      minX = Math.min(minX, c.x);
      maxX = Math.max(maxX, c.x + c.w);
    });
    return {
      dir: dir, boxes: boxes, canon: canon,
      minX: isFinite(minX) ? minX : 0, maxX: isFinite(maxX) ? maxX : 0,
      lanes: { near: [], far: [] },
      extent: { x: 0, y: 0 },
    };
  }

  function canonBox(dir, b) {
    return dir === "TB" ? { x: b.x, y: b.y, w: b.w, h: b.h } : { x: b.y, y: b.x, w: b.h, h: b.w };
  }

  function routeEdge(ctx, srcId, tgtId, ratio) {
    var dir = ctx.dir;
    var s = canonBox(dir, ctx.boxes[srcId]);
    var t = canonBox(dir, ctx.boxes[tgtId]);
    var obstacles = [];
    Object.keys(ctx.boxes).forEach(function (id) {
      if (id !== srcId && id !== tgtId) obstacles.push(canonBox(dir, ctx.boxes[id]));
    });
    var S = { x: s.x + s.w * ratio, y: s.y + s.h };
    var res = routeCanon(ctx, s, t, S, obstacles, srcId === tgtId);
    if (dir !== "TB") {
      res.points = res.points.map(function (p) { return { x: p.y, y: p.x }; });
    }
    res.points.forEach(function (p) {
      ctx.extent.x = Math.max(ctx.extent.x, p.x);
      ctx.extent.y = Math.max(ctx.extent.y, p.y);
    });
    return res;
  }

  function routeCanon(ctx, s, t, S, obstacles, selfLoop) {
    var G = ROUTE_GAP;
    var T = { x: t.x + t.w / 2, y: t.y - ARROW_GAP };
    if (!selfLoop && t.y >= S.y + 2 * G) {
      var cands = forwardCandidates(S, T, obstacles);
      // 出口正下方就落在目标顶边上时直接竖着下去，不为了对准入口圆点拐一个小弯
      // （条件 / 子流程块的出口在底边 1/4、3/4 处，下一块的入口在正中）
      if (S.x >= t.x + CORNER * 2 && S.x <= t.x + t.w - CORNER * 2) {
        cands.unshift([S, { x: S.x, y: T.y }]);
      }
      for (var i = 0; i < cands.length; i++) {
        if (!pathHits(cands[i], obstacles)) return { points: cands[i], back: false };
      }
      return { points: elbow(S, T, Math.round((S.y + T.y) / 2)), back: false };
    }
    if (!selfLoop && t.y + t.h > s.y) {
      var side = sideEntry(s, t, S);
      if (side && !pathHits(side, obstacles)) return { points: side, back: false };
    }
    return { points: backRoute(ctx, S, T), back: true };
  }

  function elbow(S, T, y) {
    if (Math.abs(S.x - T.x) < 1) return [S, { x: S.x, y: T.y }];
    return [S, { x: S.x, y: y }, { x: T.x, y: y }, T];
  }

  function forwardCandidates(S, T, obstacles) {
    var G = ROUTE_GAP;
    var mid = Math.round((S.y + T.y) / 2);
    var out = [elbow(S, T, mid), elbow(S, T, S.y + G), elbow(S, T, T.y - G)];
    var blockers = obstacles.filter(function (o) {
      return segmentsHitBox(out[0], o);
    });
    if (blockers.length) {
      var right = Math.max.apply(null, blockers.map(function (o) { return o.x + o.w; })) + G;
      var left = Math.min.apply(null, blockers.map(function (o) { return o.x; })) - G;
      [right, left].forEach(function (L) {
        if (L < 16) return;
        out.push([S, { x: S.x, y: S.y + G }, { x: L, y: S.y + G },
                  { x: L, y: T.y - G }, { x: T.x, y: T.y - G }, T]);
      });
    }
    return out;
  }

  // 同一行的目标：从起点底下横过去，再从目标的侧边进
  function sideEntry(s, t, S) {
    var G = ROUTE_GAP;
    var ty = t.y + t.h / 2;
    var y = S.y + G;
    if (t.x + t.w / 2 >= s.x + s.w / 2) {
      var ax = t.x - G;
      if (ax <= S.x) return null;
      return [S, { x: S.x, y: y }, { x: ax, y: y }, { x: ax, y: ty }, { x: t.x - ARROW_GAP, y: ty }];
    }
    var bx = t.x + t.w + G;
    if (bx >= S.x) return null;
    return [S, { x: S.x, y: y }, { x: bx, y: y }, { x: bx, y: ty }, { x: t.x + t.w + ARROW_GAP, y: ty }];
  }

  // 回流只绕开它纵向跨度内的那些功能块，不绕整张图：短回路贴着附近走，
  // 跨度大的回路自然绕得远。
  function backRoute(ctx, S, T) {
    var G = ROUTE_GAP;
    var lo = Math.min(S.y, T.y) - G, hi = Math.max(S.y, T.y) + G;
    var minX = Math.min(S.x, T.x), maxX = Math.max(S.x, T.x);
    ctx.canon.forEach(function (b) {
      if (b.y + b.h < lo || b.y > hi) return;
      minX = Math.min(minX, b.x);
      maxX = Math.max(maxX, b.x + b.w);
    });
    var center = (ctx.minX + ctx.maxX) / 2;
    var order = (S.x + T.x) / 2 < center ? ["near", "far"] : ["far", "near"];
    for (var k = 0; k < order.length; k++) {
      var side = order[k];
      var base = side === "far" ? maxX + 2 * G : minX - 2 * G;
      var step = side === "far" ? LANE_GAP : -LANE_GAP;
      var L = freeLane(ctx.lanes[side], base, step, lo, hi);
      if (side === "near" && L < 16) continue;   // 左边 / 上边贴着画布边缘了，改走另一侧
      ctx.lanes[side].push({ x: L, lo: lo, hi: hi });
      var lane = Math.round(Math.abs(L - base) / LANE_GAP);
      var off = Math.min(lane, 4) * 4;
      var y1 = S.y + G + off, y2 = T.y - G - off;
      return [S, { x: S.x, y: y1 }, { x: L, y: y1 }, { x: L, y: y2 }, { x: T.x, y: y2 }, T];
    }
    return elbow(S, T, S.y + G);
  }

  // 从 base 起按 step 往外找一条竖线位置，和已占用的回流线在纵向上重叠时就不能挨太近
  function freeLane(used, base, step, lo, hi) {
    for (var i = 0; i < 200; i++) {
      var x = base + i * step;
      var clash = used.some(function (u) {
        return Math.abs(u.x - x) < LANE_GAP - 1 && !(hi + 8 < u.lo || lo - 8 > u.hi);
      });
      if (!clash) return x;
    }
    return base + 200 * step;
  }

  function pathHits(points, obstacles) {
    return obstacles.some(function (o) { return segmentsHitBox(points, o); });
  }

  function segmentsHitBox(points, o) {
    var x0 = o.x - ROUTE_PAD, x1 = o.x + o.w + ROUTE_PAD;
    var y0 = o.y - ROUTE_PAD, y1 = o.y + o.h + ROUTE_PAD;
    for (var i = 1; i < points.length; i++) {
      var a = points[i - 1], b = points[i];
      var minX = Math.min(a.x, b.x), maxX = Math.max(a.x, b.x);
      var minY = Math.min(a.y, b.y), maxY = Math.max(a.y, b.y);
      if (maxX > x0 && minX < x1 && maxY > y0 && minY < y1) return true;
    }
    return false;
  }

  function roundedPath(points) {
    var pts = [];
    points.forEach(function (p) {
      var last = pts[pts.length - 1];
      if (last && Math.abs(last.x - p.x) < 0.5 && Math.abs(last.y - p.y) < 0.5) return;
      var prev = pts[pts.length - 2];
      // 三点共线时去掉中间点，否则会在直线中段画出一个圆角
      if (prev && last && ((prev.x === last.x && last.x === p.x) || (prev.y === last.y && last.y === p.y))) {
        pts[pts.length - 1] = p;
        return;
      }
      pts.push(p);
    });
    if (pts.length < 2) return "";
    var d = "M " + pts[0].x + " " + pts[0].y;
    for (var i = 1; i < pts.length - 1; i++) {
      var p0 = pts[i - 1], p = pts[i], p1 = pts[i + 1];
      var r = Math.min(CORNER, dist(p0, p) / 2, dist(p, p1) / 2);
      var a = towards(p, p0, r), b = towards(p, p1, r);
      d += " L " + a.x + " " + a.y + " Q " + p.x + " " + p.y + " " + b.x + " " + b.y;
    }
    var end = pts[pts.length - 1];
    return d + " L " + end.x + " " + end.y;
  }

  function dist(a, b) { return Math.abs(a.x - b.x) + Math.abs(a.y - b.y); }

  function towards(from, to, r) {
    var len = dist(from, to) || 1;
    return { x: from.x + (to.x - from.x) * r / len, y: from.y + (to.y - from.y) * r / len };
  }

  function makeEdgePath(d, edgeId, cls, arrow, onClick, ends) {
    var group = document.createElementNS(SVG_NS, "g");
    var hit = document.createElementNS(SVG_NS, "path");
    hit.setAttribute("d", d);
    hit.setAttribute("class", "edge-hit");
    hit.setAttribute("data-edge-id", edgeId);
    if (ends) {
      // 悬停一条线时把它两端的功能块标出来，线密的时候不用顺着线找
      var mark = function (on) {
        [ends.source, ends.target].forEach(function (id) {
          var el = document.querySelector('.flow-node[data-node-id="' + cssEscape(id) + '"]');
          if (el) el.classList.toggle("edge-endpoint", on);
        });
      };
      hit.addEventListener("mouseenter", function () { mark(true); });
      hit.addEventListener("mouseleave", function () { mark(false); });
    }
    hit.addEventListener("click", function (e) {
      if (Date.now() < marqueeClickBlock) {
        e.preventDefault();
        e.stopPropagation();
        return;
      }
      e.stopPropagation();
      onClick();
    });
    var path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", d);
    path.setAttribute("data-edge-id", edgeId);
    var selected = isEdgeSelected(edgeId);
    path.setAttribute("class", "edge-draw " + cls + (selected ? " edge-selected" : ""));
    path.setAttribute("marker-end", "url(#" + (selected ? "arrow-selected" : arrow) + ")");
    group.appendChild(hit);
    group.appendChild(path);
    return group;
  }

  function edgePathEl(edge, ctx, focus) {
    if (!ctx.boxes[edge.source] || !ctx.boxes[edge.target]) return null;
    var srcNode = findNode(edge.source);
    var schema = nodeSchema(srcNode);
    var outputs = Array.isArray(schema.outputs) && schema.outputs.length ? schema.outputs : ["out"];
    var parallel = srcNode && srcNode.type === "parallel";
    if (parallel) outputs = ["default"];
    var idx = edge.branch ? outputs.indexOf(edge.branch) : 0;
    if (idx < 0) idx = 0;
    var route = routeEdge(ctx, edge.source, edge.target, portRatio(idx, outputs.length));

    var cls = "";
    var arrow = "arrow-default";
    if (parallel || edge.branch === "branch") {
      cls = "branch-parallel";
      arrow = "arrow-parallel";
    } else if (edge.branch === "true") {
      cls = "branch-true"; arrow = "arrow-true";
    } else if (edge.branch === "false") {
      cls = "branch-false"; arrow = "arrow-false";
    }
    if (route.back) cls += " edge-back";
    if (focus && (focus[edge.source] || focus[edge.target])) cls += " edge-related";

    return makeEdgePath(roundedPath(route.points), edge.id, cls.trim(), arrow, function () {
      selectEdge(edge.id);
    }, edge);
  }

  function startConnect(sourceId, branch) {
    connectState = { sourceId: sourceId, branch: branch };
    setStatus("拖到目标节点上松开鼠标以连线（Esc 取消）");
  }

  function finishConnect(targetId) {
    if (!connectState) return;
    if (connectState.sourceId === targetId) { connectState = null; return; }
    var srcNode = findNode(connectState.sourceId);
    var isParallel = srcNode && srcNode.type === "parallel";
    if (isParallel) {
      var dup = state.graph.edges.some(function (e) {
        return e.source === connectState.sourceId && e.target === targetId;
      });
      if (dup) { connectState = null; setStatus(""); return; }
    }
    captureUndo();
    if (!isParallel) {
      state.graph.edges = state.graph.edges.filter(function (e) {
        return !(e.source === connectState.sourceId && e.branch === connectState.branch);
      });
    }
    var id = "e_" + Date.now();
    state.graph.edges.push({
      id: id,
      source: connectState.sourceId,
      target: targetId,
      branch: isParallel ? "branch" : connectState.branch,
    });
    if (isParallel) syncParallelBranches();
    connectState = null;
    markDirty();
    setStatus("");
    renderCanvas();
    renderInspector();
  }

  document.addEventListener("mousemove", function (e) {
    if (marqueeState) {
      var p = clientToGraph(e);
      marqueeState.x1 = p.x;
      marqueeState.y1 = p.y;
      if (!marqueeState.moved &&
          Math.abs(e.clientX - marqueeState.sx) < 4 &&
          Math.abs(e.clientY - marqueeState.sy) < 4) {
        return;
      }
      marqueeState.moved = true;
      updateMarqueeEl();
      return;
    }
    if (!dragState) return;
    // 点击选中时鼠标几乎总会抖几像素；不到阈值就当点击，不改坐标、不标未保存。
    if (!dragState.moved) {
      if (Math.abs(e.clientX - dragState.startX) < 4 &&
          Math.abs(e.clientY - dragState.startY) < 4) {
        return;
      }
      dragState.moved = true;
      captureUndo();
    }
    var dx = (e.clientX - dragState.startX) / state.zoom,
        dy = (e.clientY - dragState.startY) / state.zoom;
    // 按被拖的那一块吸附到网格，整组用同一个位移，块之间的相对位置不变。
    // 按住 Alt 临时不吸附，用来微调。
    var lead = (dragState.origins || []).filter(function (o) { return o.id === dragState.id; })[0];
    if (lead && !e.altKey) {
      dx = snapToGrid(lead.x + dx) - lead.x;
      dy = snapToGrid(lead.y + dy) - lead.y;
    }
    (dragState.origins || []).forEach(function (origin) {
      var n = findNode(origin.id);
      if (!n) return;
      n.x = origin.x + dx;
      n.y = origin.y + dy;
    });
    renderCanvas();
  });
  document.addEventListener("mouseup", function () {
    if (marqueeState) finishMarquee();
    if (dragState && dragState.moved) {
      markDirty();
      if (dragState.keepGroup && dragState.origins && dragState.origins.length > 1) {
        setStatus("已移动 " + dragState.origins.length + " 个功能块");
      }
    }
    dragState = null;
  });
  document.addEventListener("click", function (e) {
    if (Date.now() >= marqueeClickBlock) return;
    var canvas = document.getElementById("canvas-wrapper");
    if (!canvas || e.target === canvas || (e.target.closest && e.target.closest("#canvas-wrapper"))) {
      e.preventDefault();
      e.stopPropagation();
    }
  }, true);
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && connectState) {
      connectState = null;
      setStatus("");
    }
    var mod = e.ctrlKey || e.metaKey;
    if (mod && !e.altKey && (e.key === "z" || e.key === "Z")) {
      if (isModalTextTarget(e.target)) return;
      e.preventDefault();
      if (e.shiftKey) redoEdit();
      else undoEdit();
      return;
    }
    if (mod && !e.shiftKey && (e.key === "y" || e.key === "Y")) {
      if (isModalTextTarget(e.target)) return;
      e.preventDefault();
      redoEdit();
      return;
    }
    if (e.key === "Delete") {
      if (isTextEntry(e.target)) return;
      if (state.selectedEdgeId && !selectionNodeIds().length) deleteEdge(state.selectedEdgeId);
      else deleteSelected();
    }
    // 复制/粘贴/再生一个。放行条件比上面的 Ctrl+Z 更宽：任何输入框里都放行
    // （Ctrl+C 得照常复制文字），而且只要有弹窗开着就不接——那会儿用户在跟弹窗
    // 打交道，往背后的画布塞一个节点纯属意外。
    var key = (e.key || "").toLowerCase();
    if (mod && !e.altKey && !e.shiftKey && (key === "c" || key === "v" || key === "d")) {
      if (isTypingTarget(e.target) || document.querySelector(".modal-box")) return;
      e.preventDefault();   // Ctrl+D 默认是加书签，必须拦住
      if (key === "c") copySelectedNode();
      else if (key === "v") pasteNode();
      else duplicateSelectedNode();
    }
  });

  function forgetSelection() {
    state.selectedNodeId = null;
    state.selectedNodeIds = [];
    state.selectedEdgeId = null;
    state.selectedEdgeIds = [];
  }

  function isNodeSelected(id) {
    if (state.selectedNodeIds && state.selectedNodeIds.indexOf(id) >= 0) return true;
    return state.selectedNodeId === id;
  }

  function isEdgeSelected(id) {
    if (state.selectedEdgeId === id) return true;
    return !!(state.selectedEdgeIds && state.selectedEdgeIds.indexOf(id) >= 0);
  }

  function selectedEdgeIdList() {
    var ids = [];
    if (state.selectedEdgeId) ids.push(state.selectedEdgeId);
    (state.selectedEdgeIds || []).forEach(function (id) {
      if (ids.indexOf(id) < 0) ids.push(id);
    });
    return ids;
  }

  function selectNode(id) {
    state.selectedNodeId = id;
    state.selectedNodeIds = [id];
    state.selectedEdgeId = null;
    state.selectedEdgeIds = [];
    renderCanvas();
    renderInspector();
  }

  function selectEdge(edgeId) {
    state.selectedEdgeId = edgeId;
    state.selectedEdgeIds = [];
    state.selectedNodeId = null;
    state.selectedNodeIds = [];
    renderCanvas();
    renderInspector();
  }

  function selectGroup(nodeIds, edgeIds) {
    state.selectedNodeIds = nodeIds.slice();
    state.selectedEdgeIds = edgeIds.slice();
    state.selectedNodeId = nodeIds.length === 1 ? nodeIds[0] : null;
    state.selectedEdgeId = null;
    renderCanvas();
    renderInspector();
  }

  function clearSelection() {
    forgetSelection();
    renderCanvas();
    renderInspector();
  }

  function findEdge(edgeId) {
    for (var i = 0; i < state.graph.edges.length; i++) {
      if (state.graph.edges[i].id === edgeId) return state.graph.edges[i];
    }
    var links = parallelBranchLinks();
    for (var j = 0; j < links.length; j++) {
      if (links[j].id === edgeId) return links[j];
    }
    return null;
  }

  function deleteEdge(edgeId) {
    var edge = findEdge(edgeId);
    if (!edge) return;
    captureUndo();
    if (edge.virtual) {
      state.graph.edges = state.graph.edges.filter(function (e) {
        return !(e.source === edge.source && e.target === edge.target);
      });
    } else {
      state.graph.edges = state.graph.edges.filter(function (e) { return e.id !== edgeId; });
    }
    // 并行块的支路同时记在 params.branches 里，而同步会按它把连线补回来；
    // 不先从这里拿掉，删掉的支路线马上又出现。
    var src = findNode(edge.source);
    if (src && src.type === "parallel" && src.params && Array.isArray(src.params.branches)) {
      src.params.branches = src.params.branches.filter(function (t) { return t !== edge.target; });
    }
    syncParallelBranches();
    if (state.selectedEdgeId === edgeId) state.selectedEdgeId = null;
    state.selectedEdgeIds = (state.selectedEdgeIds || []).filter(function (id) { return id !== edgeId; });
    markDirty();
    renderCanvas();
    renderInspector();
  }

  // ── 6. 属性检查器 ────────────────────────────────────────────────────────

  var VAR_SCOPES = [
    { id: "private", label: "private" },
    { id: "protected", label: "protected" },
    { id: "public", label: "public" },
  ];

  function normalizeScope(scope) {
    if (scope === "graph" || scope === "auto" || scope === "private") return "private";
    if (scope === "global" || scope === "extern" || scope === "public") return "public";
    if (scope === "child" || scope === "static" || scope === "protected") return "protected";
    return "protected";
  }

  function contextVars() {
    var vars = state.graph && state.graph.context_vars;
    if (!vars || typeof vars !== "object" || Array.isArray(vars)) {
      vars = {};
      if (state.graph) state.graph.context_vars = vars;
    }
    return vars;
  }

  function varScopeMap() {
    var scopes = state.graph && state.graph.var_scope;
    if (!scopes || typeof scopes !== "object" || Array.isArray(scopes)) {
      scopes = {};
      if (state.graph) state.graph.var_scope = scopes;
    }
    return scopes;
  }

  function literalVarName(raw) {
    var name = String(raw == null ? "" : raw).trim();
    if (!name || name.indexOf("{{") >= 0) return "";
    if (!/^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*$/.test(name)) return "";
    return name;
  }

  function ensureDefaultVarScopes() {
    if (!state.graph) return false;
    var scopes = varScopeMap();
    var changed = false;
    Object.keys(localVariableSources()).forEach(function (name) {
      if (scopes[name]) return;
      scopes[name] = "protected";
      changed = true;
    });
    return changed;
  }

  function declareVar(name) {
    var vars = contextVars();
    var created = false;
    if (!Object.prototype.hasOwnProperty.call(vars, name)) {
      vars[name] = "";
      created = true;
    }
    var scopes = varScopeMap();
    if (!scopes[name]) {
      scopes[name] = "protected";
      created = true;
    }
    return created;
  }

  function localVariableSources() {
    var sources = {};
    Object.keys(contextVars()).forEach(function (key) { sources[key] = "默认"; });
    (state.graph.nodes || []).forEach(function (node) {
      if (!node || !node.params) return;
      if (node.type !== "set_variable" && node.type !== "condition") return;
      var name = literalVarName(node.params.var);
      if (!name) return;
      if (!sources[name]) sources[name] = node.type === "set_variable" ? "设置变量" : "条件";
      else if (node.type === "set_variable" && sources[name] !== "默认") sources[name] = "设置变量";
    });
    return sources;
  }

  function externalVariables() {
    var found = [];
    var seen = {};
    var mine = localVariableSources();
    var graphs = state.graphsById || {};
    Object.keys(graphs).forEach(function (id) {
      if (id === state.flowId) return;
      var graph = graphs[id] || {};
      var scopes = graph.var_scope || {};
      var values = graph.context_vars || {};
      Object.keys(scopes).forEach(function (name) {
        if (mine[name] || seen[name]) return;
        var scope = scopes[name];
        scope = normalizeScope(scope);
        if (scope !== "public" && scope !== "protected") return;
        seen[name] = true;
        found.push({
          name: name,
          value: Object.prototype.hasOwnProperty.call(values, name) ? values[name] : "",
          scope: scope,
          from: id,
        });
      });
    });
    return found;
  }

  function availableVarNames() {
    var names = Object.keys(localVariableSources());
    externalVariables().forEach(function (item) {
      if (names.indexOf(item.name) < 0) names.push(item.name);
    });
    names.sort();
    return names;
  }

  function refreshOtherGraphs() {
    var project = state.project;
    if (!project) return;
    api(projectBase() + "/flows").then(function (res) {
      var ids = (res.flows || []).map(function (item) {
        return typeof item === "string" ? item : item.id;
      }).filter(function (id) { return id && id !== state.flowId; });
      var next = {};
      if (state.project === project && state.flowId && state.graph) {
        next[state.flowId] = state.graph;
      }
      return Promise.all(ids.map(function (id) {
        return api(projectBase() + "/flows/" + encodeURIComponent(id)).then(function (one) {
          if (one && one.success && one.graph) next[id] = one.graph;
        });
      })).then(function () { return next; });
    }).then(function (next) {
      if (state.project !== project || !next) return;
      state.graphsById = next;
      renderInspector();
    }).catch(function () {});
  }

  function formatVarValue(value) {
    if (value === null || value === undefined) return "";
    if (typeof value === "string") return value;
    if (typeof value === "number" || typeof value === "boolean") return String(value);
    try { return JSON.stringify(value); } catch (e) { return String(value); }
  }

  function parseVarValue(text) {
    var raw = String(text == null ? "" : text);
    var trimmed = raw.trim();
    if (trimmed === "") return "";
    if (trimmed === "true") return true;
    if (trimmed === "false") return false;
    if (/^-?(?:0|[1-9]\d*)(?:\.\d+)?$/.test(trimmed)) return Number(trimmed);
    if ((trimmed.charAt(0) === "{" && trimmed.charAt(trimmed.length - 1) === "}") ||
        (trimmed.charAt(0) === "[" && trimmed.charAt(trimmed.length - 1) === "]") ||
        (trimmed.charAt(0) === "\"" && trimmed.charAt(trimmed.length - 1) === "\"")) {
      try { return JSON.parse(trimmed); } catch (e) { return raw; }
    }
    return raw;
  }

  function renameVariableUses(oldName, newName) {
    (state.graph.nodes || []).forEach(function (node) {
      if (!node || !node.params) return;
      if ((node.type === "set_variable" || node.type === "condition") && node.params.var === oldName) {
        node.params.var = newName;
      }
    });
  }

  function variableStillUsed(name) {
    return (state.graph.nodes || []).some(function (node) {
      return node && node.params &&
        (node.type === "set_variable" || node.type === "condition") &&
        node.params.var === name;
    });
  }

  function ctxField(labelText, control) {
    var row = document.createElement("div");
    row.className = "ctx-field";
    var label = document.createElement("span");
    label.className = "ctx-field-label";
    label.textContent = labelText;
    row.appendChild(label);
    row.appendChild(control);
    return row;
  }

  function makeScopeSelect(value, disabled) {
    var scope = document.createElement("select");
    scope.className = "ctx-scope";
    scope.title = "private 仅当前流程；protected 当前流程、同项目流程和子流程，改完立刻可见；public 所有流程都可以访问";
    scope.disabled = !!disabled;
    VAR_SCOPES.forEach(function (item) {
      var opt = document.createElement("option");
      opt.value = item.id;
      opt.textContent = item.label;
      scope.appendChild(opt);
    });
    scope.value = normalizeScope(value);
    return scope;
  }

  function appendVariableEditor(box, key, source) {
    var block = document.createElement("div");
    block.className = "ctx-var-block";
    var name = document.createElement("input");
    name.value = key;
    name.title = "变量名";
    var scope = makeScopeSelect(varScopeMap()[key], false);
    var del = document.createElement("button");
    del.className = "ctx-del";
    del.type = "button";
    del.textContent = "删除";
    name.addEventListener("change", function () {
      var next = literalVarName(name.value);
      if (next === key) return;
      if (!next) {
        setStatus("变量名只能是字母、数字、下划线和点");
        name.value = key;
        return;
      }
      if (Object.prototype.hasOwnProperty.call(contextVars(), next) || varScopeMap()[next]) {
        setStatus("已有同名变量 " + next);
        name.value = key;
        return;
      }
      captureUndo();
      var current = contextVars();
      if (Object.prototype.hasOwnProperty.call(current, key)) {
        current[next] = current[key];
        delete current[key];
      }
      var scopes = varScopeMap();
      scopes[next] = normalizeScope(scopes[key]);
      delete scopes[key];
      renameVariableUses(key, next);
      markDirty();
      renderInspector();
    });
    scope.addEventListener("change", function () {
      if (normalizeScope(varScopeMap()[key]) === scope.value && varScopeMap()[key] === scope.value) return;
      captureUndo();
      varScopeMap()[key] = scope.value;
      if (!Object.prototype.hasOwnProperty.call(contextVars(), key)) contextVars()[key] = "";
      markDirty();
      setStatus(key + " 的变量类型改为 " + scope.value);
    });
    del.addEventListener("click", function () {
      if (variableStillUsed(key)) {
        setStatus(key + " 还被本图的设置变量或条件用着，先改那些节点再删");
        return;
      }
      captureUndo();
      delete contextVars()[key];
      delete varScopeMap()[key];
      markDirty();
      renderInspector();
      setStatus("已删除流程变量 " + key);
    });
    var typeRow = ctxField("变量类型", scope);
    typeRow.appendChild(del);
    block.appendChild(typeRow);
    block.appendChild(ctxField("变量", name));

    var value = document.createElement("input");
    var stored = Object.prototype.hasOwnProperty.call(contextVars(), key) ? contextVars()[key] : "";
    value.value = formatVarValue(stored);
    value.title = "默认值";
    value.placeholder = "默认值";
    value.addEventListener("change", function () {
      var parsed = parseVarValue(value.value);
      if (Object.prototype.hasOwnProperty.call(contextVars(), key) &&
          formatVarValue(contextVars()[key]) === formatVarValue(parsed)) return;
      captureUndo();
      contextVars()[key] = parsed;
      if (!varScopeMap()[key]) varScopeMap()[key] = "protected";
      markDirty();
      setStatus("已改流程变量 " + key + " = " + formatVarValue(parsed));
    });
    block.appendChild(ctxField("默认值", value));
    var origin = document.createElement("p");
    origin.className = "ctx-var-origin";
    origin.textContent = "来源：" + source;
    block.appendChild(origin);
    box.appendChild(block);
  }

  function appendContextVars(body) {
    if (!state.graph) return;
    var box = document.createElement("div");
    box.className = "ctx-vars";
    var title = document.createElement("h4");
    title.textContent = "流程变量";
    bindTip(title, "这里列出本图正在用的变量，以及同项目里 protected、public 的变量。设置变量可以下拉选择，也可以直接输入。没单独指定类型时，按 protected 写入流程的 var_scope。private 仅当前流程；protected 当前流程、同项目流程和子流程可以访问，改完立刻可见；public 所有流程都可以访问。数字直接填 1，文本直接填 abc，不用加引号。改完要点保存。");
    box.appendChild(title);

    var sources = localVariableSources();
    Object.keys(sources).sort().forEach(function (key) {
      appendVariableEditor(box, key, sources[key]);
    });

    externalVariables().forEach(function (item) {
      var block = document.createElement("div");
      block.className = "ctx-var-block";
      var name = document.createElement("input");
      name.value = item.name;
      name.disabled = true;
      var value = document.createElement("input");
      value.value = formatVarValue(item.value);
      value.disabled = true;
      block.appendChild(ctxField("变量类型", makeScopeSelect(item.scope, true)));
      block.appendChild(ctxField("变量", name));
      block.appendChild(ctxField("默认值", value));
      var origin = document.createElement("p");
      origin.className = "ctx-var-origin";
      origin.textContent = "来源：" + item.from;
      block.appendChild(origin);
      box.appendChild(block);
    });

    var add = document.createElement("div");
    add.className = "ctx-var-row";
    var addName = document.createElement("input");
    addName.placeholder = "新变量名";
    var addValue = document.createElement("input");
    addValue.placeholder = "默认值";
    var addBtn = document.createElement("button");
    addBtn.className = "ctx-del";
    addBtn.type = "button";
    addBtn.textContent = "添加";
    function commitAdd() {
      var next = addName.value.trim();
      if (!next) {
        setStatus("先填变量名");
        return;
      }
      if (!/^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*$/.test(next)) {
        setStatus("变量名只能是字母、数字、下划线和点");
        return;
      }
      if (localVariableSources()[next]) {
        setStatus("已有同名变量 " + next);
        return;
      }
      captureUndo();
      contextVars()[next] = parseVarValue(addValue.value);
      if (!varScopeMap()[next]) varScopeMap()[next] = "protected";
      markDirty();
      renderInspector();
      setStatus("已添加流程变量 " + next);
    }
    addBtn.addEventListener("click", commitAdd);
    addName.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") commitAdd();
    });
    addValue.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") commitAdd();
    });
    add.appendChild(addName);
    add.appendChild(addValue);
    add.appendChild(addBtn);
    box.appendChild(add);
    body.appendChild(box);
  }

  // 对齐以框选范围为准（和 Figma / Visio 一样）：左对齐 = 都靠到最左那块的左边。
  // 等距只调间隔不调总跨度，首尾两块不动。
  var ALIGN_ACTIONS = [
    { mode: "left", text: "⇤ 左对齐" },
    { mode: "hcenter", text: "↔ 水平居中", hint: "上→下的图里用它把一列块对成一条竖线" },
    { mode: "right", text: "⇥ 右对齐" },
    { mode: "top", text: "⤒ 顶对齐" },
    { mode: "vcenter", text: "↕ 垂直居中", hint: "左→右的图里用它把一行块对成一条横线" },
    { mode: "bottom", text: "⤓ 底对齐" },
    { mode: "hdist", text: "⋯ 水平等距", min: 3 },
    { mode: "vdist", text: "⋮ 垂直等距", min: 3 },
  ];

  function alignToolbar(count) {
    var box = document.createElement("div");
    box.className = "align-box";
    var title = document.createElement("div");
    title.className = "align-title";
    title.textContent = "对齐与分布";
    box.appendChild(title);
    ALIGN_ACTIONS.forEach(function (a) {
      var btn = document.createElement("button");
      btn.textContent = a.text;
      btn.disabled = count < (a.min || 2);
      btn.title = btn.disabled ? "至少框选 " + a.min + " 块才能等距" : (a.hint || a.text.slice(2));
      btn.addEventListener("click", function () { alignSelection(a.mode); });
      box.appendChild(btn);
    });
    return box;
  }

  function alignSelection(mode) {
    var items = selectionNodeIds().map(function (id) {
      var b = nodeBox(id);
      return b ? { node: findNode(id), x: b.x, y: b.y, w: b.w, h: b.h } : null;
    }).filter(Boolean);
    if (items.length < 2) return;
    var left = Math.min.apply(null, items.map(function (i) { return i.x; }));
    var right = Math.max.apply(null, items.map(function (i) { return i.x + i.w; }));
    var top = Math.min.apply(null, items.map(function (i) { return i.y; }));
    var bottom = Math.max.apply(null, items.map(function (i) { return i.y + i.h; }));
    captureUndo();
    if (mode === "hdist" || mode === "vdist") {
      var horiz = mode === "hdist";
      items.sort(function (a, b) { return horiz ? a.x - b.x : a.y - b.y; });
      var used = items.reduce(function (s, i) { return s + (horiz ? i.w : i.h); }, 0);
      var gap = ((horiz ? right - left : bottom - top) - used) / (items.length - 1);
      var at = horiz ? left : top;
      items.forEach(function (i) {
        if (horiz) i.node.x = Math.round(at); else i.node.y = Math.round(at);
        at += (horiz ? i.w : i.h) + gap;
      });
    } else {
      items.forEach(function (i) {
        var n = i.node;
        if (mode === "left") n.x = left;
        else if (mode === "hcenter") n.x = Math.round((left + right) / 2 - i.w / 2);
        else if (mode === "right") n.x = right - i.w;
        else if (mode === "top") n.y = top;
        else if (mode === "vcenter") n.y = Math.round((top + bottom) / 2 - i.h / 2);
        else if (mode === "bottom") n.y = bottom - i.h;
      });
    }
    markDirty();
    renderCanvas();
    setStatus("已对齐 " + items.length + " 个功能块，Ctrl+Z 可撤销");
  }

  function renderInspector() {
    var body = $("#inspector-body");
    body.innerHTML = "";

    if (state.selectedEdgeId) {
      renderEdgeInspector(body, state.selectedEdgeId);
      appendContextVars(body);
      return;
    }

    if (state.selectedNodeIds && state.selectedNodeIds.length > 1) {
      var picked = state.selectedNodeIds.length;
      var linked = (state.selectedEdgeIds || []).length;
      body.innerHTML = '<p class="hint">已框选 ' + picked + ' 个功能块、' + linked +
        ' 条连线。拖其中一块，整组连同连线一起移动。Ctrl+C 复制，Ctrl+V 粘贴，Ctrl+D 原地再生，Delete 删除。双击其中一块可改这一块的参数。</p>';
      body.appendChild(alignToolbar(picked));
      appendContextVars(body);
      return;
    }

    var node = state.selectedNodeId ? findNode(state.selectedNodeId) : null;
    if (!node) {
      body.innerHTML = '<p class="hint">点击功能块编辑参数，点击连线可查看或删除。在空白处拖出矩形可框选多个功能块和连线，再 Ctrl+C / Ctrl+V 整组复制。本流程的默认变量在下面的「流程变量」里改。</p>';
      appendContextVars(body);
      return;
    }

    var schema = nodeSchema(node);

    body.appendChild(makeField("string", "id", node.id, false, function (v) {
      renameNodeId(node, v);
    }));
    body.appendChild(makeField("string", "label（展示名）", node.label, false, function (v) {
      if ((node.label || "") === v) return;
      captureUndo();
      node.label = v; markDirty(); renderCanvas();
    }));

    var startRow = document.createElement("div");
    startRow.className = "field-row";
    var startBtn = document.createElement("button");
    startBtn.textContent = (state.graph.start === node.id) ? "★ 已是起点" : "设为起点";
    startBtn.disabled = state.graph.start === node.id;
    startBtn.addEventListener("click", function () {
      captureUndo();
      state.graph.start = node.id; markDirty(); renderCanvas(); renderInspector();
    });
    startRow.appendChild(startBtn);
    body.appendChild(startRow);
    appendReviewItems(body, node);

    (schema.fields || []).forEach(function (field) {
      if (field.name === "var" && (node.type === "set_variable" || node.type === "condition")) {
        body.appendChild(makeVarField(node, field));
        return;
      }
      var value = node.params[field.name];
      if (value === undefined) value = field.default !== undefined ? field.default : "";
      var displayValue = (field.type === "json" && typeof value !== "string")
        ? JSON.stringify(value, null, 2) : value;
      // 标了 allow_free_text 的下拉框，在本项目没提供候选值时降级成文本输入，
      // 否则会出现一个永远只有占位项的空下拉框，根本没法填（比如 WRC 的步骤名
      // 本就是自由文本，没有枚举可选）。
      var fieldType = field.type;
      if (fieldType === "select" && field.allow_free_text &&
          !(field.options && field.options.length)) {
        fieldType = "text";
      }
      var row = makeField(fieldType, field.label || field.name, displayValue, false, function (v) {
        var coerced = coerceFieldValue(field, v);
        if (sameParamValue(node.params[field.name], coerced)) return;
        captureUndo();
        node.params[field.name] = coerced;
        if (node.type === "wait_for_command" && field.name === "event_name") {
          var defs = field.option_defaults || {};
          var tpl = Object.prototype.hasOwnProperty.call(defs, coerced) ? defs[coerced] : {};
          node.params.dryrun_params = JSON.parse(JSON.stringify(tpl));
          markDirty();
          renderCanvas();
          renderInspector();
          return;
        }
        markDirty();
        renderCanvas();   // params.branches 改了要重画并行分支线
      }, field.options);
      if (field.hint) bindLabelTip(row, field.hint);
      body.appendChild(row);
      if (node.type === "wait_for_command" && field.name === "event_name") {
        body.appendChild(makeSignalOptionTools(node, field));
      }
    });

    // 子流程节点：给一个直接跳进去编辑的入口。复杂功能块（比如 ConST 的装表）
    // 就藏在子流程里，主图上只看得到一个块，没有这个按钮就得回顶部下拉里翻。
    if (node.type === "sub_flow" && node.params.flow) {
      var openRow = document.createElement("div");
      openRow.className = "field-row";
      var openBtn = document.createElement("button");
      openBtn.className = "btn-open-subflow";
      openBtn.textContent = "✎ 打开子流程「" + node.params.flow + "」";
      openBtn.title = "切换到这张子流程图去编辑它的内容和顺序";
      openBtn.addEventListener("click", function () {
        var target = node.params.flow;
        guardUnsaved(function () {
          var sel = $("#flow-select");
          if (sel) sel.value = target;
          loadFlow(target);
        });
      });
      openRow.appendChild(openBtn);
      body.appendChild(openRow);
    }

    renderNodeEdgeList(body, node);

    var delBtn = document.createElement("button");
    delBtn.className = "btn-delete";
    delBtn.textContent = "🗑 删除节点";
    delBtn.addEventListener("click", function () { deleteNode(node.id); });
    body.appendChild(delBtn);
  }

  function nodeTitleOf(id) {
    var n = findNode(id);
    return n ? (n.label || n.id) : id + "（不存在）";
  }

  // 选中节点时，把与它相连的所有连线列出来，可以逐条查看（点击定位）或直接删除。
  // 画布上连线密集时，靠点线本身去选很容易点偏，这个列表是更可靠的入口。
  function renderNodeEdgeList(body, node) {
    var related = [];
    state.graph.edges.forEach(function (e) {
      if (e.source === node.id) related.push({ edge: e, dir: "out" });
      else if (e.target === node.id) related.push({ edge: e, dir: "in" });
    });
    parallelBranchLinks().forEach(function (l) {
      if (l.source === node.id) related.push({ edge: l, dir: "out" });
      else if (l.target === node.id) related.push({ edge: l, dir: "in" });
    });

    var title = document.createElement("div");
    title.className = "palette-category";
    title.textContent = "相关连线（" + related.length + "）";
    body.appendChild(title);

    if (!related.length) {
      var hint = document.createElement("p");
      hint.className = "hint";
      hint.textContent = "该节点还没有任何连线";
      body.appendChild(hint);
    }

    related.forEach(function (item) {
      var e = item.edge;
      var row = document.createElement("div");
      row.className = "edge-row";

      var desc = document.createElement("span");
      desc.className = "edge-desc";
      var other = (item.dir === "out") ? e.target : e.source;
      desc.textContent = (item.dir === "out" ? "→ " : "← ") + nodeTitleOf(other);
      desc.title = e.source + " → " + e.target;
      row.appendChild(desc);

      var when = document.createElement("span");
      when.className = "edge-when";
      var srcN = findNode(e.source);
      when.textContent = (e.virtual || (srcN && srcN.type === "parallel")) ? "并行支路" : (e.branch || "default");
      row.appendChild(when);

      var viewBtn = document.createElement("button");
      viewBtn.textContent = "查看";
      viewBtn.addEventListener("click", function () { selectEdge(e.id); });
      row.appendChild(viewBtn);

      var delBtn = document.createElement("button");
      delBtn.textContent = "删除";
      delBtn.addEventListener("click", function () { deleteEdge(e.id); });
      row.appendChild(delBtn);

      body.appendChild(row);
    });
    appendContextVars(body);
  }

  function renderEdgeInspector(body, edgeId) {
    var edge = findEdge(edgeId);
    if (!edge) {
      body.innerHTML = '<p class="hint">该连线已不存在</p>';
      return;
    }

    var srcNode = findNode(edge.source);
    var isParallelLine = edge.virtual || (srcNode && srcNode.type === "parallel");

    var title = document.createElement("div");
    title.className = "palette-category";
    title.textContent = isParallelLine ? "并行支路" : "连线";
    body.appendChild(title);

    body.appendChild(makeField("string", "起点节点", nodeTitleOf(edge.source), true, function () {}));
    body.appendChild(makeField("string", "终点节点", nodeTitleOf(edge.target), true, function () {}));

    if (isParallelLine) {
      var note = document.createElement("p");
      note.className = "hint";
      note.textContent = "从并行节点拉出的线就是一条独立线程。删除这条线即撤销该支路。";
      body.appendChild(note);
    } else {
      var outputs = nodeSchema(srcNode || { type: "" }).outputs;
      outputs = (outputs && outputs.length) ? outputs : ["default"];
      body.appendChild(makeField("select", "分支（when）", edge.branch || outputs[0], false, function (v) {
        var next = (v === "default" || v === "out") ? null : v;
        if (edge.branch === next) return;
        captureUndo();
        edge.branch = next;
        markDirty();
        renderCanvas();
      }, outputs));
    }

    var jumpRow = document.createElement("div");
    jumpRow.className = "field-row";
    var jumpBtn = document.createElement("button");
    jumpBtn.textContent = "选中起点节点";
    jumpBtn.addEventListener("click", function () { selectNode(edge.source); });
    jumpRow.appendChild(jumpBtn);
    body.appendChild(jumpRow);

    var delBtn = document.createElement("button");
    delBtn.className = "btn-delete";
    delBtn.textContent = "🗑 删除这条连线";
    delBtn.addEventListener("click", function () { deleteEdge(edge.id); });
    body.appendChild(delBtn);
  }

  function sameParamValue(a, b) {
    if (a === b) return true;
    if ((a === undefined || a === null || a === "") &&
        (b === undefined || b === null || b === "")) return true;
    if (typeof a === "object" && typeof b === "object") {
      try { return JSON.stringify(a) === JSON.stringify(b); } catch (e) { return false; }
    }
    return false;
  }

  function coerceFieldValue(field, raw) {
    if (field.type === "checkbox") return !!raw;
    if (field.type === "number") {
      if (raw === "" || raw === null || raw === undefined) return null;
      var n = Number(raw);
      return isNaN(n) ? null : n;
    }
    if (field.type === "json") {
      try { return JSON.parse(raw); } catch (e) { return raw; }
    }
    return raw;
  }

  function makeVarField(node, field) {
    var value = node.params[field.name];
    if (value === undefined || value === null) value = "";
    var row = document.createElement("div");
    row.className = "field-row";
    var label = document.createElement("label");
    label.textContent = field.label || "变量名";
    row.appendChild(label);
    var input = document.createElement("input");
    input.type = "text";
    input.placeholder = "输入新变量，或从列表选择";
    input.setAttribute("list", "var-choices");
    input.value = value;
    var list = document.getElementById("var-choices");
    if (!list) {
      list = document.createElement("datalist");
      list.id = "var-choices";
      document.body.appendChild(list);
    }
    list.innerHTML = "";
    availableVarNames().forEach(function (name) {
      var opt = document.createElement("option");
      opt.value = name;
      list.appendChild(opt);
    });
    input.addEventListener("change", function () {
      var next = input.value.trim();
      if (sameParamValue(node.params[field.name], next)) return;
      captureUndo();
      node.params[field.name] = next;
      var literal = literalVarName(next);
      if (literal && !externalVariables().some(function (item) { return item.name === literal; })) {
        declareVar(literal);
      }
      markDirty();
      renderCanvas();
      renderInspector();
    });
    row.appendChild(input);
    bindLabelTip(row, field.hint ||
      "可直接输入，也可下拉选择本图能用的变量。新名字会记进流程变量，可见性默认是 protected。");
    return row;
  }

  function fieldTipEl() {
    var tip = document.getElementById("field-tip");
    if (tip) return tip;
    tip = document.createElement("div");
    tip.id = "field-tip";
    tip.className = "field-tip";
    tip.hidden = true;
    document.body.appendChild(tip);
    return tip;
  }

  function showFieldTip(anchor, text) {
    var tip = fieldTipEl();
    tip.textContent = text;
    tip.hidden = false;
    var rect = anchor.getBoundingClientRect();
    tip.style.left = Math.max(8, rect.left) + "px";
    tip.style.top = (rect.bottom + 6) + "px";
    var box = tip.getBoundingClientRect();
    if (box.right > window.innerWidth - 8) {
      tip.style.left = Math.max(8, window.innerWidth - box.width - 8) + "px";
    }
  }

  function hideFieldTip() {
    var tip = document.getElementById("field-tip");
    if (tip) tip.hidden = true;
  }

  function bindTip(el, text) {
    if (!el || !text) return;
    el.classList.add("has-tip");
    el.addEventListener("mouseenter", function () { showFieldTip(el, text); });
    el.addEventListener("mouseleave", hideFieldTip);
  }

  function bindLabelTip(row, text) {
    bindTip(row.querySelector("label"), text);
  }

  function makeField(type, labelText, value, readOnly, onChange, options) {
    var row = document.createElement("div");
    row.className = "field-row";
    var label = document.createElement("label");
    label.textContent = labelText;
    row.appendChild(label);

    var input;
    if (type === "checkbox") {
      input = document.createElement("input");
      input.type = "checkbox";
      input.checked = (value === true || value === "true" || value === 1 || value === "1");
    } else if (type === "select") {
      input = document.createElement("select");
      var opts = options || [];
      // 还没选过值时给个占位项。不然 select 匹配不到任何 option 会显示成一片空白，
      // 看起来像"没有选项可选"，实际上展开就有。
      if (value === undefined || value === null || value === "") {
        var placeholder = document.createElement("option");
        placeholder.value = "";
        placeholder.textContent = "— 请选择（共 " + opts.length + " 项）—";
        placeholder.className = "opt-placeholder";
        input.appendChild(placeholder);
      }
      // 当前值不在候选列表里：{{变量}} 是流程图里的合法引用，不是配错；
      // 其它才标成「当前配置中不存在」（例如点位已从 robot_config 删掉）。
      if (value !== undefined && value !== null && value !== "" && opts.indexOf(value) < 0) {
        var missing = document.createElement("option");
        missing.value = value;
        var isTpl = typeof value === "string" && /^\{\{[\s\S]+\}\}$/.test(value.trim());
        missing.textContent = isTpl ? (value + "（流程变量）") : (value + "（当前配置中不存在）");
        missing.className = isTpl ? "opt-template" : "opt-missing";
        input.appendChild(missing);
      }
      opts.forEach(function (opt) {
        var o = document.createElement("option");
        o.value = opt; o.textContent = opt;
        input.appendChild(o);
      });
      input.value = value;
    } else if (type === "json") {
      input = document.createElement("textarea");
      input.value = value;
    } else {
      input = document.createElement("input");
      input.type = (type === "number") ? "number" : "text";
      input.value = (value === null || value === undefined) ? "" : value;
    }
    if (readOnly) input.disabled = true;
    // change 要等失焦才触发。点画布/别的节点会先拆掉输入框，改动就丢了。
    // input 在每次按键/勾选时立刻写回内存；select 再听 change 兜底。
    if (type === "checkbox") {
      input.addEventListener("change", function () { onChange(input.checked); });
    } else {
      input.addEventListener("input", function () { onChange(input.value); });
      input.addEventListener("change", function () { onChange(input.value); });
    }
    row.appendChild(input);
    return row;
  }

  // ── 等待外部命令：给下拉框增删「外部值」选项 ─────────────────────────────
  //
  // 每个项目要等的外部值各不相同。这里把新名字写进该项目 robot_config.json 的
  // flow_signals，下拉框立刻多一项；外部系统用 FLOW_SIGNAL 命令
  // （params.event_name=名字）或直接用这个名字当 cmd_type 就能唤醒它。

  function makeSignalOptionTools(node, field) {
    var row = document.createElement("div");
    row.className = "field-row signal-tools";
    var allowed = canEditProject("edit_flow");

    var addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.textContent = "＋ 添加外部值选项";
    addBtn.title = "新增一个外部值：命令名（cmd_type）和 params 示例。写入 robot_config.json 的 flow_signals，同时出现在「运行控制」的模拟 HTTP 发送里";
    addBtn.disabled = !allowed;
    addBtn.addEventListener("click", function () { openSignalDialog(node, field, null); });
    row.appendChild(addBtn);

    var current = node.params.event_name;
    var custom = field.custom_options || [];
    if (current && custom.indexOf(current) >= 0) {
      var editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.textContent = "✎ 修改「" + current + "」的 params";
      editBtn.disabled = !allowed;
      editBtn.addEventListener("click", function () { openSignalDialog(node, field, current); });
      row.appendChild(editBtn);

      var delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "danger";
      delBtn.textContent = "－ 删除「" + current + "」";
      delBtn.title = "只删下拉框和模拟发送模板里的自定义选项；已用到它的流程图节点不会被改动";
      delBtn.disabled = !allowed;
      delBtn.addEventListener("click", function () {
        showModal({
          title: "删除外部值选项",
          message: "从本项目删除「" + current + "」？已经用到它的节点保持原值，但会显示为「当前配置中不存在」，模拟发送里的模板也会消失。",
          buttons: [
            { text: "删除", danger: true, action: function () {
              api(projectBase() + "/flow-signals", "POST", { name: current, action: "remove" })
                .then(function (res) {
                  if (!res.success) { log("删除外部值失败: " + (res.message || ""), "failure"); return; }
                  log(res.message, "success");
                  refreshNodeTypes();
                }).catch(function (e) { log("删除外部值异常: " + e.message, "failure"); });
            } },
            { text: "取消", action: null },
          ],
        });
      });
      row.appendChild(delBtn);
    }
    var tip = document.createElement("p");
    tip.className = "hint";
    tip.textContent = "外部系统发这个 cmd_type（或 cmd_type=\"FLOW_SIGNAL\" 加 params.event_name）就能唤醒本节点。";
    row.appendChild(tip);
    return row;
  }

  /**
   * 添加 / 修改外部值：命令名 + params。
   * 保存后写进 flow_signals，下拉框、演练默认入参、「运行控制」模拟 HTTP 发送模板同时更新。
   * editName 非空表示修改已有的自定义外部值（命令名不可改）。
   */
  function openSignalDialog(node, field, editName) {
    var customParams = (field && field.option_defaults) || {};
    var builtin = ((field && field.options) || []).filter(function (n) {
      return (field.custom_options || []).indexOf(n) < 0;
    });

    var content = document.createElement("div");
    content.className = "signal-dialog";

    var nameLabel = document.createElement("label");
    nameLabel.textContent = "命令名（cmd_type）";
    var nameIn = document.createElement("input");
    nameIn.type = "text";
    nameIn.className = "signal-name-input";
    nameIn.placeholder = "例如 PLC_READY、BOX_ARRIVED";
    nameIn.value = editName || "";
    nameIn.disabled = !!editName;
    nameLabel.appendChild(nameIn);
    content.appendChild(nameLabel);

    var paramLabel = document.createElement("label");
    paramLabel.textContent = "params（JSON 对象，没有参数就写 {}）";
    var paramIn = document.createElement("textarea");
    paramIn.className = "signal-params-input";
    paramIn.rows = 7;
    paramIn.spellcheck = false;
    var initial = editName ? (customParams[editName] || {}) : (node.params.dryrun_params || {});
    paramIn.value = JSON.stringify(initial, null, 2);
    paramLabel.appendChild(paramIn);
    content.appendChild(paramLabel);

    var preview = document.createElement("pre");
    preview.className = "signal-preview";
    content.appendChild(preview);
    var err = document.createElement("p");
    err.className = "pose-errors";
    content.appendChild(err);

    function parseParams() {
      var text = paramIn.value.trim() || "{}";
      var parsed;
      try { parsed = JSON.parse(text); } catch (e) { return { error: "params 不是合法 JSON: " + e.message }; }
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        return { error: "params 必须是 JSON 对象，例如 {\"box_id\": 1}" };
      }
      return { value: parsed };
    }
    function refreshPreview() {
      var p = parseParams();
      preview.textContent = p.error
        ? p.error
        : "将出现在「模拟 HTTP 发送」里：\n" + JSON.stringify({
          cmd_id: (nameIn.value.trim() || "NAME") + "_001",
          cmd_type: nameIn.value.trim() || "NAME",
          params: p.value,
        }, null, 2);
    }
    nameIn.addEventListener("input", refreshPreview);
    paramIn.addEventListener("input", refreshPreview);
    refreshPreview();

    showModal({
      title: editName ? "修改外部值「" + editName + "」" : "添加外部值",
      message: "命令名就是外部系统要发的 cmd_type；params 是示例入参，会用在演练默认入参和「运行控制」的模拟 HTTP 发送模板里。",
      content: content,
      wide: true,
      buttons: [
        { text: editName ? "保存" : "添加", primary: true, keepOpen: true, action: function (close) {
          var name = nameIn.value.trim();
          if (!name) { err.textContent = "命令名不能为空"; return; }
          if (!editName && builtin.indexOf(name) >= 0) {
            err.textContent = "「" + name + "」是本项目内置命令，直接在下拉框选它即可"; return;
          }
          var p = parseParams();
          if (p.error) { err.textContent = p.error; return; }
          api(projectBase() + "/flow-signals", "POST", { name: name, action: "add", params: p.value })
            .then(function (res) {
              if (!res.success) { err.textContent = res.message || "保存失败"; return; }
              close();
              log(res.message + "（写入 " + (res.path || "robot_config.json") + "，模拟 HTTP 发送模板同步更新）", "success");
              captureUndo();
              node.params.event_name = name;
              node.params.dryrun_params = JSON.parse(JSON.stringify(p.value));
              markDirty();
              renderCanvas();
              refreshNodeTypes();
            }).catch(function (e) { err.textContent = "请求异常: " + e.message; });
        } },
        { text: "取消", action: null },
      ],
    });
    setTimeout(function () { (editName ? paramIn : nameIn).focus(); }, 0);
  }

  /** 当前项目可选的机器人编号（后端按本项目 robot_config 生成，和节点上的 robot_id 下拉框同源）。 */
  function robotChoices() {
    var types = state.nodeTypes || {};
    var names = Object.keys(types);
    for (var i = 0; i < names.length; i++) {
      var fields = (types[names[i]] && types[names[i]].fields) || [];
      for (var j = 0; j < fields.length; j++) {
        if (fields[j].options_source === "robots" && fields[j].options && fields[j].options.length) {
          return fields[j].options.slice();
        }
      }
    }
    return [];
  }

  // ── 7. 工具栏动作：保存 / 校验 / 演练 ───────────────────────────────────

  function currentGraphPayload() {
    syncParallelBranches();
    ensureDefaultVarScopes();
    // 同 normalizeGraph：先透传编辑器不直接编辑的顶层字段（id / name / description / role），
    // 只重建自己管的那几项。否则保存一次就把这些字段抹掉了。
    var payload = {};
    Object.keys(state.graph).forEach(function (key) {
      if (key !== "nodes" && key !== "edges") payload[key] = state.graph[key];
    });
    payload.start = state.graph.start;
    payload.enabled = !!state.graph.enabled;
    payload.nodes = state.graph.nodes.map(function (n) {
      return { id: n.id, type: n.type, label: n.label, params: n.params, x: n.x, y: n.y };
    });
    payload.edges = state.graph.edges.map(function (e) {
      return { id: e.id, source: e.source, target: e.target, when: e.branch || "default" };
    });
    if (!state.graph.context_vars) delete payload.context_vars;
    return payload;
  }

  function saveFlow(done) {
    if (!state.flowId) {
      log("请先新建或选择一个流程", "failure");
      if (done) done(false);
      return;
    }
    api(projectBase() + "/flows/" + encodeURIComponent(state.flowId), "POST", {
      graph: currentGraphPayload(),
    }).then(function (res) {
      if (res.success) {
        markClean();   // 清掉"（未保存）"标记
        if (state.graph.enabled && state.exclusiveEnabled) {
          Object.keys(state.enabledById).forEach(function (id) {
            state.enabledById[id] = false;
          });
        }
        state.enabledById[state.flowId] = !!state.graph.enabled;
        if (!state.graphsById) state.graphsById = {};
        state.graphsById[state.flowId] = state.graph;
        updateUnsavedUi();
        log("已保存流程 '" + state.flowId + "'", "success");
        setStatus("已保存", "ok");
      } else {
        log("保存失败: " + res.message, "failure");
        setStatus("保存失败", "error");
      }
      if (done) done(!!res.success);
    }).catch(function (e) {
      log("保存请求异常: " + e.message, "failure");
      setStatus("保存失败", "error");
      if (done) done(false);
    });
  }

  function fileStamp() {
    var d = new Date();
    function z(n) { return (n < 10 ? "0" : "") + n; }
    return d.getFullYear() + z(d.getMonth() + 1) + z(d.getDate()) + "_" +
           z(d.getHours()) + z(d.getMinutes()) + z(d.getSeconds());
  }

  function downloadJsonFile(filename, obj) {
    var blob = new Blob([JSON.stringify(obj, null, 2)], { type: "application/json;charset=utf-8" });
    var url = URL.createObjectURL(blob);
    var a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    setTimeout(function () {
      URL.revokeObjectURL(url);
      if (a.parentNode) a.parentNode.removeChild(a);
    }, 800);
  }

  function openFlowExport() {
    var box = document.createElement("div");
    box.className = "export-panel";

    var p = document.createElement("p");
    p.textContent = "软件更新会替换镜像里的流程图。更新前把流程输出到本机，更新后再导入即可迁回。" +
                    "若现场已把 /config/flows 挂到宿主机，日常保存本身就在机外，仍建议更新前再导出一份。";
    box.appendChild(p);

    var picker = document.createElement("input");
    picker.type = "file";
    picker.accept = ".json,application/json";
    picker.style.display = "none";
    picker.addEventListener("change", function () {
      var file = picker.files && picker.files[0];
      picker.value = "";
      if (file) importFlowFile(file);
    });

    var actions = document.createElement("div");
    actions.className = "export-actions";

    function addAction(label, hint, primary, onClick) {
      var btn = document.createElement("button");
      if (primary) btn.className = "primary";
      var t = document.createElement("span");
      t.textContent = label;
      var s = document.createElement("small");
      s.textContent = hint;
      btn.appendChild(t);
      btn.appendChild(s);
      btn.addEventListener("click", onClick);
      actions.appendChild(btn);
    }

    addAction("输出当前流程", "一份可直接放回 flows/ 目录的 JSON", true, function () {
      exportCurrentFlow();
    });
    addAction("输出本项目全部流程", "迁移包，更新后一次性导回当前项目下的所有图", false, function () {
      exportAllFlows();
    });
    addAction("导入流程文件…", "识别单份 JSON 或全部流程迁移包", false, function () {
      picker.click();
    });
    box.appendChild(actions);
    box.appendChild(picker);

    showModal({
      title: "流程输出 / 迁移",
      content: box,
      buttons: [{ text: "关闭", action: null }],
    });
  }

  function exportCurrentFlow() {
    if (!state.flowId) {
      log("请先新建或选择一个流程再输出", "failure");
      return;
    }
    var name = state.project + "_" + state.flowId + "_" + fileStamp() + ".json";
    downloadJsonFile(name, currentGraphPayload());
    log("已输出当前流程 '" + state.flowId + "' -> " + name, "success");
    setStatus("已输出当前流程", "ok");
  }

  function exportAllFlows() {
    if (!state.project) {
      log("请先选择项目", "failure");
      return;
    }
    setStatus("正在汇总本项目流程…");
    api(projectBase() + "/flows").then(function (listRes) {
      if (!listRes.success) {
        log("导出失败: " + (listRes.message || "无法列出流程"), "failure");
        setStatus("导出失败", "error");
        return;
      }
      var ids = (listRes.flows || []).map(function (item) {
        return (typeof item === "string") ? item : item.id;
      }).filter(Boolean);
      var fetches = ids.map(function (id) {
        return api(projectBase() + "/flows/" + encodeURIComponent(id)).then(function (one) {
          return { id: id, graph: (one && one.success) ? one.graph : null };
        });
      });
      return Promise.all(fetches).then(function (rows) {
        var flows = {};
        var failed = [];
        rows.forEach(function (row) {
          if (row.graph) flows[row.id] = row.graph;
          else failed.push(row.id);
        });
        if (state.flowId) flows[state.flowId] = currentGraphPayload();
        var outIds = Object.keys(flows);
        if (!outIds.length) {
          log("当前项目没有可输出的流程", "failure");
          setStatus("导出失败", "error");
          return;
        }
        var pack = {
          format: "robot_connect.flow_pack",
          version: 1,
          exported_at: fileStamp(),
          project: state.project,
          flows: flows,
        };
        var name = state.project + "_flows_" + fileStamp() + ".json";
        downloadJsonFile(name, pack);
        log("已输出本项目 " + outIds.length + " 份流程 -> " + name, "success");
        if (failed.length) {
          log("以下流程读取失败，未写入包: " + failed.join("、"), "failure");
        }
        setStatus("已输出全部流程", "ok");
      });
    }).catch(function (e) {
      log("导出请求异常: " + e.message, "failure");
      setStatus("导出失败", "error");
    });
  }

  function guessFlowIdFromFilename(name) {
    var base = String(name || "").replace(/^.*[\\/]/, "");
    base = base.replace(/\.json$/i, "");
    base = base.replace(/_\d{8}_\d{6}$/, "");
    if (state.project && base.indexOf(state.project + "_") === 0) {
      base = base.slice(state.project.length + 1);
    }
    if (base === "flows" || !base) return "imported_flow";
    return base;
  }

  function parseImportedJson(obj, filename) {
    if (!obj || typeof obj !== "object") return null;
    if (obj.format === "robot_connect.flow_pack" ||
        (obj.flows && typeof obj.flows === "object" && !Array.isArray(obj.flows) && !obj.nodes)) {
      return { pack: true, project: obj.project || "", flows: obj.flows || {} };
    }
    if (obj.graph && obj.graph.nodes) {
      var id1 = obj.flow_id || obj.id || guessFlowIdFromFilename(filename);
      var flows1 = {};
      flows1[id1] = obj.graph;
      return { pack: false, project: obj.project || "", flows: flows1 };
    }
    if (Array.isArray(obj.nodes)) {
      var id2 = guessFlowIdFromFilename(filename);
      var flows2 = {};
      flows2[id2] = obj;
      return { pack: false, project: "", flows: flows2 };
    }
    return null;
  }

  function importFlowFile(file) {
    var reader = new FileReader();
    reader.onerror = function () {
      log("读取文件失败", "failure");
    };
    reader.onload = function () {
      var obj;
      try {
        obj = JSON.parse(String(reader.result || ""));
      } catch (e) {
        log("导入失败: JSON 无法解析 — " + e.message, "failure");
        return;
      }
      var parsed = parseImportedJson(obj, file.name);
      if (!parsed) {
        log("导入失败: 不是流程 JSON，也不是迁移包", "failure");
        return;
      }
      var ids = Object.keys(parsed.flows);
      if (!ids.length) {
        log("导入失败: 文件里没有流程图", "failure");
        return;
      }
      if (parsed.pack && parsed.project && parsed.project !== state.project) {
        if (!window.confirm(
              "这份迁移包来自项目 " + parsed.project +
              "，当前打开的是 " + state.project + "。\n\n仍要导入到当前项目吗？")) {
          return;
        }
      }
      var msg = parsed.pack
        ? ("将导入 " + ids.length + " 份流程到 " + state.project +
           "：\n" + ids.join("、") + "\n\n同名流程会被覆盖（服务器会先留一份备份）。")
        : ("将导入流程 '" + ids[0] + "'。若已存在会被覆盖（服务器会先留一份备份）。");
      if (!window.confirm(msg)) return;
      applyImportedFlows(parsed.flows, parsed.project);
    };
    reader.readAsText(file, "utf-8");
  }

  function applyImportedFlows(flows, sourceProject) {
    api(projectBase() + "/import", "POST", {
      format: "robot_connect.flow_pack",
      project: sourceProject || state.project,
      flows: flows,
    }).then(function (res) {
      if (res.success) {
        finishImport(res);
        return;
      }
      if (isMissingApi(res)) {
        return importFlowsViaSave(flows);
      }
      log("导入失败: " + (res.message || "未知错误"), "failure");
      setStatus("导入失败", "error");
      (res.warnings || []).forEach(function (w) { log(w, "failure"); });
    }).catch(function (e) {
      log("导入请求异常: " + e.message, "failure");
    });
  }

  function isMissingApi(res) {
    var msg = (res && res.message) ? String(res.message) : "";
    return msg.indexOf("Not Found:") === 0;
  }

  function finishImport(res) {
    var written = res.written || [];
    log((res.message || "导入完成") + (written.length
          ? "：" + written.map(function (w) { return w.id; }).join("、")
          : ""), "success");
    (res.warnings || []).forEach(function (w) { log(w, "info"); });
    setStatus("导入完成", "ok");
    var prefer = state.flowId;
    if (written.length && written.every(function (w) { return w.id !== prefer; })) {
      prefer = written[0].id;
    }
    markClean();
    reloadFlowList(prefer);
  }

  function importFlowsViaSave(flows) {
    var ids = Object.keys(flows);
    var written = [];
    var warnings = [];
    var chain = Promise.resolve();
    ids.forEach(function (id) {
      chain = chain.then(function () {
        return api(projectBase() + "/flows/" + encodeURIComponent(id), "POST", {
          graph: flows[id],
        }).then(function (res) {
          if (res && res.success) {
            written.push({ id: id, path: res.path || "" });
          } else {
            warnings.push("'" + id + "' 写入失败: " + ((res && res.message) || "未知错误"));
            ((res && res.errors) || []).forEach(function (e) {
              warnings.push("'" + id + "' " + e);
            });
          }
        });
      });
    });
    return chain.then(function () {
      if (!written.length) {
        log("导入失败: 没有写入任何流程", "failure");
        warnings.forEach(function (w) { log(w, "failure"); });
        setStatus("导入失败", "error");
        return;
      }
      finishImport({
        message: "已导入 " + written.length + " 份流程",
        written: written,
        warnings: warnings,
      });
    });
  }

  function reloadFlowList(preferId) {
    return api(projectBase() + "/flows").then(function (flowsRes) {
      state.exclusiveEnabled = !!flowsRes.exclusive_enabled;
      state.enabledById = {};
      state.roleById = {};
      var sel = $("#sel-flow");
      sel.innerHTML = "";
      var entries = (flowsRes.flows || []).map(function (item) {
        return (typeof item === "string") ? { id: item, enabled: false } : item;
      });
      var startId = "";
      var preferOk = false;
      entries.forEach(function (entry) {
        state.enabledById[entry.id] = !!entry.enabled;
        state.roleById[entry.id] = entry.role || "entry";
        var opt = document.createElement("option");
        opt.value = entry.id;
        sel.appendChild(opt);
        if (entry.id === preferId) preferOk = true;
        if (entry.enabled && !startId) startId = entry.id;
      });
      if (preferOk) startId = preferId;
      else if (!startId && entries.length) startId = entries[0].id;
      updateUnsavedUi();
      if (startId) loadFlow(startId);
      else newEmptyGraph();
    }).catch(function (e) {
      log("刷新流程列表失败: " + e.message, "failure");
    });
  }

  function reviewItemsFor(nodeId) {
    var fromGraph = (state.graph.review_items || []).filter(function (item) {
      return item && item.node === nodeId;
    });
    var fromProposal = [];
    if (state.proposal) {
      fromProposal = (state.proposal.review_items || []).filter(function (item) {
        return item && item.node === nodeId;
      });
    }
    return fromGraph.concat(fromProposal);
  }

  function appendReviewItems(body, node) {
    var items = (state.graph.review_items || []).filter(function (item) {
      return item && item.node === node.id;
    });
    if (!items.length) return;
    var box = document.createElement("div");
    box.className = "field-row";
    var title = document.createElement("div");
    title.className = "field-hint";
    title.textContent = "待核对";
    box.appendChild(title);
    items.forEach(function (item, index) {
      var row = document.createElement("div");
      row.className = "proposal-op";
      var text = document.createElement("span");
      text.textContent = (item.field ? item.field + "：" : "") + (item.note || "这个值还没有出处");
      var btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = "已核对";
      btn.addEventListener("click", function () {
        captureUndo();
        state.graph.review_items = (state.graph.review_items || []).filter(function (old) {
          return old !== item;
        });
        markDirty();
        renderCanvas();
        renderInspector();
      });
      row.appendChild(text);
      row.appendChild(btn);
      box.appendChild(row);
    });
    body.appendChild(box);
  }

  function proposalUrl() {
    return projectBase() + "/flows/" + encodeURIComponent(state.flowId || "tmp") + "/proposal";
  }

  function opText(op) {
    if (!op) return "";
    if (op.op === "add_node") return "添加「" + (op.label || op.id) + "」";
    if (op.op === "remove_node") return "删除「" + op.id + "」";
    if (op.op === "set_params") return "修改「" + op.id + "」的参数";
    if (op.op === "set_label") return "重命名「" + op.id + "」";
    if (op.op === "connect") return "连接 " + op.source + " → " + op.target;
    if (op.op === "disconnect") return "断开 " + (op.id || (op.source + " → " + op.target));
    if (op.op === "set_start") return "把「" + op.id + "」设为起点";
    if (op.op === "create_subflow") return "附上未保存的子流程 " + (op.flow_id || op.flow || "");
    return op.op || "未知操作";
  }

  var EVIDENCE_KIND_TEXT = {
    existing_config: "项目配置",
    existing_flow: "图上原值",
    user_answer: "你的回答",
    user_message: "你的原话",
    derived: "由已核验的值算出",
    document: "接口文档",
  };

  /** 每条操作后面标出：哪些现场数值有出处，哪些要用户核对。 */
  function appendEvidenceBadges(textEl, proposal, op) {
    var proven = (op.evidence || []).filter(function (item) { return item && item.verified === true; });
    var touched = op.params ? Object.keys(op.params) : null;
    var open = (proposal.review_items || []).filter(function (item) {
      if (!item || (item.node !== op.id && item.node !== op.source && item.node !== op.target)) return false;
      return !touched || !item.field || touched.indexOf(item.field) >= 0;
    });
    if (proven.length) {
      var ok = document.createElement("span");
      ok.className = "evidence-badge ok";
      ok.textContent = " ✓ 有出处 " + proven.length;
      ok.title = proven.map(function (item) {
        var quote = item.quote ? "：「" + item.quote + "」" : (item.ref ? "：" + item.ref : "");
        return (item.field ? item.field + " ← " : "") + (EVIDENCE_KIND_TEXT[item.kind] || item.kind) + quote;
      }).join("\n");
      textEl.appendChild(ok);
    }
    if (open.length) {
      var warn = document.createElement("span");
      warn.className = "evidence-badge warn";
      warn.textContent = " ⚠ 待核对 " + open.map(function (item) { return item.field || "整块"; }).join("、");
      warn.title = open.map(function (item) {
        return (item.field ? item.field + "＝" + item.value + "：" : "") + (item.note || "这个值还没有出处");
      }).join("\n");
      textEl.appendChild(warn);
    }
  }

  function renderProposalBar() {
    var bar = $("#proposal-bar");
    if (!bar) return;
    var proposal = state.proposal;
    bar.hidden = !proposal;
    if (!proposal) {
      bar.classList.remove("folded");
      var fold = $("#btn-proposal-fold");
      if (fold) fold.textContent = "收起";
      return;
    }
    $("#proposal-summary").textContent = proposal.summary || "修改提案";
    var list = $("#proposal-ops");
    list.innerHTML = "";
    (proposal.ops || []).forEach(function (op, index) {
      var row = document.createElement("div");
      row.className = "proposal-op";
      var text = document.createElement("span");
      text.textContent = opText(op) + (op.reason ? "（" + op.reason + "）" : "");
      appendEvidenceBadges(text, proposal, op);
      var accept = document.createElement("button");
      accept.type = "button";
      accept.textContent = "接受";
      accept.addEventListener("click", function () { acceptProposalOp(index); });
      var reject = document.createElement("button");
      reject.type = "button";
      reject.textContent = "拒绝";
      reject.addEventListener("click", function () { rejectProposalOp(index); });
      row.appendChild(text);
      row.appendChild(accept);
      row.appendChild(reject);
      list.appendChild(row);
    });
  }

  function absorbAppliedGraph(serverGraph, subflows) {
    var keep = {
      layout: state.graph.layout,
      enabled: state.graph.enabled,
      id: state.graph.id,
      name: state.graph.name,
      description: state.graph.description,
      role: state.graph.role,
      context_vars: state.graph.context_vars,
      var_scope: state.graph.var_scope,
    };
    var next = normalizeGraph(Object.assign({}, serverGraph, keep));
    next.review_items = serverGraph.review_items || state.graph.review_items || [];
    state.graph = next;
    Object.keys(subflows || {}).forEach(function (id) {
      state.draftSubflows[id] = subflows[id];
    });
  }

  function mergeReviewItems(items) {
    var list = (state.graph.review_items || []).slice();
    (items || []).forEach(function (item) {
      var dup = list.some(function (old) {
        return old.node === item.node && old.field === item.field && old.note === item.note;
      });
      if (!dup) list.push(item);
    });
    state.graph.review_items = list;
  }

  function closeProposal(accepted) {
    state.proposal = null;
    renderProposalBar();
    renderCanvas();
    renderInspector();
    if (accepted) {
      log("提案已接受。改动还在画布上，要点保存才会写入服务器。", "success");
      setStatus("提案已接受，尚未保存", "ok");
    } else {
      log("已放弃这份提案", "info");
      setStatus("已放弃提案");
    }
  }

  function refreshProposalPreview() {
    var proposal = state.proposal;
    if (!proposal || !(proposal.ops || []).length) {
      if (proposal) closeProposal(true);
      return;
    }
    api(proposalUrl(), "POST", {
      graph: currentGraphPayload(),
      proposal: proposal,
      check_hash: proposal.checkHash !== false,
    }).then(function (res) {
      if (!res.success) {
        (res.errors || [res.message]).forEach(function (e) { if (e) log("提案: " + e, "failure"); });
        setStatus("提案不能套用", "error");
        state.proposal = null;
        renderProposalBar();
        renderCanvas();
        return;
      }
      var wrapped = Object.assign({}, res.graph, {
        layout: state.graph.layout,
        enabled: state.graph.enabled,
        role: state.graph.role,
        name: state.graph.name,
        description: state.graph.description,
      });
      proposal.previewGraph = normalizeGraph(wrapped);
      proposal.marks = res.marks || {};
      if (res.ops && res.ops.length === proposal.ops.length) proposal.ops = res.ops;
      if (res.review_items) proposal.review_items = res.review_items;
      proposal.base_hash = proposal.base_hash || res.base_hash;
      renderProposalBar();
      renderCanvas();
      setStatus(proposal.summary || "正在预览提案");
    });
  }

  function loadProposalFile(file) {
    var reader = new FileReader();
    reader.onload = function () {
      var proposal;
      try { proposal = JSON.parse(reader.result); }
      catch (e) {
        log("提案不是合法的 JSON", "failure");
        return;
      }
      if (!proposal || !Array.isArray(proposal.ops)) {
        if (proposal && Array.isArray(proposal.nodes)) {
          log("这是流程图，不是修改提案。提案文件里要有 ops 数组，每一项是 add_node、connect 这样的操作。", "failure");
        } else {
          log("提案文件里要有 ops 数组，每一项是 add_node、connect 这样的操作。", "failure");
        }
        return;
      }
      state.proposal = {
        base_hash: proposal.base_hash || "",
        summary: proposal.summary || "",
        ops: proposal.ops,
        review_items: proposal.review_items || [],
        checkHash: true,
        previewGraph: null,
        marks: {},
      };
      refreshProposalPreview();
    };
    reader.readAsText(file);
  }

  function acceptProposalOp(index, andThen) {
    var proposal = state.proposal;
    if (!proposal || !proposal.ops[index]) {
      if (andThen) andThen(false);
      return;
    }
    var op = proposal.ops[index];
    captureUndo();
    api(proposalUrl(), "POST", {
      graph: currentGraphPayload(),
      apply: true,
      op: op,
      session_id: proposal.session_id || "",
    }).then(function (res) {
      if (!res.success) {
        log("接受失败: " + (res.message || ""), "failure");
        undoEdit();
        if (andThen) andThen(false);
        return;
      }
      absorbAppliedGraph(res.graph, res.subflows);
      // 没有出处的值，服务器已经随这条操作写进 res.graph.review_items；这里只补助手主动标出的项。
      mergeReviewItems((proposal.review_items || []).filter(function (item) {
        if (item.origin !== "assistant_flag") return false;
        if (item.node !== op.id && item.node !== op.source && item.node !== op.target) return false;
        return !op.params || !item.field || Object.prototype.hasOwnProperty.call(op.params, item.field);
      }));
      proposal.ops.splice(index, 1);
      proposal.checkHash = false;
      markDirty();
      renderInspector();
      if (!proposal.ops.length) closeProposal(true);
      else if (!andThen) refreshProposalPreview();
      if (andThen) andThen(true);
    });
  }

  function rejectProposalOp(index) {
    var proposal = state.proposal;
    if (!proposal) return;
    proposal.ops.splice(index, 1);
    proposal.checkHash = false;
    if (!proposal.ops.length) closeProposal(false);
    else refreshProposalPreview();
  }

  function acceptAllProposalOps() {
    function step() {
      if (!state.proposal || !state.proposal.ops.length) return;
      acceptProposalOp(0, function (ok) {
        if (ok && state.proposal && state.proposal.ops.length) step();
      });
    }
    step();
  }

  function setSideTab(which) {
    var assistant = which === "assistant";
    var props = $("#tab-props");
    var tab = $("#tab-assistant");
    if (props) props.classList.toggle("on", !assistant);
    if (tab) tab.classList.toggle("on", assistant);
    var body = $("#inspector-body");
    var pane = $("#assistant-pane");
    if (body) body.hidden = assistant;
    if (pane) pane.hidden = !assistant;
  }

  function refreshAssistantStatus() {
    return fetch("/api/assistant/status", { cache: "no-store", headers: authHeaders() })
      .then(function (resp) { return resp.json(); })
      .then(function (res) {
        var tab = $("#tab-assistant");
        if (!tab) return;
        tab.hidden = false;
        if (!res.enabled) {
          var off = $("#assistant-notice");
          if (off) off.textContent = "助手还没启用。维护者点下方「接口配置」勾选启用并保存，然后启动助手进程。";
          return;
        }
        var notice = $("#assistant-notice");
        if (!notice) return;
        if (!res.reachable) {
          notice.textContent = "助手已在配置里打开，但服务没启动。在仓库目录运行 python -m flow_assistant。";
          return;
        }
        var seen = false;
        try { seen = sessionStorage.getItem("assistantCloudNotice") === "1"; } catch (e) {}
        notice.textContent = seen ? "" : (res.cloud_notice || "");
        try { sessionStorage.setItem("assistantCloudNotice", "1"); } catch (e) {}
      })
      .catch(function () {
        var tab = $("#tab-assistant");
        if (tab) tab.hidden = true;
      });
  }

  var ASSISTANT_HISTORY_KEY = "flowAssistantHistory";
  var ASSISTANT_HISTORY_LIMIT = 20;

  function assistantHistoryKey(project, flowId) {
    return (project || "") + "\n" + (flowId || "");
  }

  function readAssistantHistory() {
    try {
      var all = JSON.parse(window.localStorage.getItem(ASSISTANT_HISTORY_KEY) || "{}");
      return all && typeof all === "object" ? all : {};
    } catch (e) {
      return {};
    }
  }

  function assistantTurns(project, flowId) {
    var list = readAssistantHistory()[assistantHistoryKey(project, flowId)];
    return Array.isArray(list) ? list : [];
  }

  function writeAssistantTurns(project, flowId, list) {
    var all = readAssistantHistory();
    var key = assistantHistoryKey(project, flowId);
    if (!list.length) delete all[key];
    else all[key] = list.slice(-ASSISTANT_HISTORY_LIMIT);
    try { window.localStorage.setItem(ASSISTANT_HISTORY_KEY, JSON.stringify(all)); } catch (e) {}
  }

  function saveAssistantRecord(project, flowId, record) {
    var list = assistantTurns(project, flowId).filter(function (item) { return item.id !== record.id; });
    list.push({
      id: record.id,
      question: record.question || "",
      answer: record.answer || "",
      folded: !!record.folded,
    });
    writeAssistantTurns(project, flowId, list);
  }

  function renderAssistantHistory() {
    var logEl = $("#assistant-log");
    if (!logEl) return;
    logEl.innerHTML = "";
    var list = assistantTurns(state.project, state.flowId);
    if (list.length > ASSISTANT_HISTORY_LIMIT) {
      list = list.slice(-ASSISTANT_HISTORY_LIMIT);
      writeAssistantTurns(state.project, state.flowId, list);
    }
    list.forEach(function (item) {
      appendAssistantTurn(item.question, item);
    });
  }

  function linkifyAnswer(el, text) {
    el.innerHTML = "";
    var ids = {};
    (state.graph.nodes || []).forEach(function (node) { ids[node.id] = true; });
    var keys = Object.keys(ids).sort(function (a, b) { return b.length - a.length; });
    if (!keys.length) {
      el.textContent = text;
      return;
    }
    var re = new RegExp("(" + keys.map(function (id) {
      return id.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    }).join("|") + ")");
    text.split(re).forEach(function (part) {
      if (!ids[part]) {
        el.appendChild(document.createTextNode(part));
        return;
      }
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "node-link";
      btn.textContent = part;
      btn.addEventListener("click", function () { selectNode(part); });
      el.appendChild(btn);
    });
  }

  function appendAssistantTurn(question, saved) {
    var logEl = $("#assistant-log");
    var turn = document.createElement("article");
    turn.className = "assistant-turn";
    var recordId = (saved && saved.id) || (Date.now().toString(36) + Math.random().toString(36).slice(2, 8));
    turn.dataset.recordId = recordId;
    turn.dataset.answer = (saved && saved.answer) || "";
    var asked = document.createElement("div");
    asked.className = "assistant-question";
    asked.textContent = question;
    var answer = document.createElement("div");
    answer.className = "assistant-answer" + (saved && saved.folded ? " folded" : "");
    var tools = document.createElement("div");
    tools.className = "assistant-answer-tools";
    var fold = document.createElement("button");
    fold.type = "button";
    fold.className = "assistant-fold";
    fold.textContent = saved && saved.folded ? "展开" : "收起";
    var remove = document.createElement("button");
    remove.type = "button";
    remove.className = "assistant-delete";
    remove.textContent = "删除";
    var body = document.createElement("div");
    body.className = "assistant-answer-body";
    var project = state.project;
    var flowId = state.flowId;
    var dropped = false;
    function persist() {
      if (dropped) return;
      saveAssistantRecord(project, flowId, {
        id: recordId,
        question: question,
        answer: turn.dataset.answer || "",
        folded: answer.classList.contains("folded"),
      });
    }
    fold.addEventListener("click", function () {
      var folded = answer.classList.toggle("folded");
      fold.textContent = folded ? "展开" : "收起";
      persist();
    });
    remove.addEventListener("click", function () {
      dropped = true;
      var list = assistantTurns(project, flowId).filter(function (item) { return item.id !== recordId; });
      writeAssistantTurns(project, flowId, list);
      turn.remove();
    });
    var extras = document.createElement("div");
    extras.className = "assistant-extras";
    var textEl = document.createElement("div");
    textEl.className = "assistant-text";
    body.appendChild(extras);
    body.appendChild(textEl);
    body.extrasEl = extras;
    body.textEl = textEl;
    body.openCards = [];
    if (saved && saved.answer) linkifyAnswer(textEl, saved.answer);
    tools.appendChild(fold);
    tools.appendChild(remove);
    answer.appendChild(tools);
    answer.appendChild(body);
    turn.appendChild(asked);
    turn.appendChild(answer);
    logEl.appendChild(turn);
    logEl.scrollTop = logEl.scrollHeight;
    if (!saved) persist();
    body.persistAnswer = function (text) {
      turn.dataset.answer = text || "";
      persist();
      var live = document.querySelector('.assistant-turn[data-record-id="' + recordId + '"] .assistant-answer-body');
      if (live && live !== body && live.textEl) linkifyAnswer(live.textEl, turn.dataset.answer);
    };
    return body;
  }

  var ASSISTANT_SETTINGS_KEY = "flowAssistantSettings";

  function assistantSettings() {
    var out = { edit: false, style: "guide" };
    try {
      var saved = JSON.parse(window.localStorage.getItem(ASSISTANT_SETTINGS_KEY) || "{}");
      if (saved && typeof saved === "object") {
        out.edit = saved.edit === true;
        out.style = saved.style === "fast" ? "fast" : "guide";
      }
    } catch (e) {}
    return out;
  }

  function saveAssistantSettings(patch) {
    var next = Object.assign(assistantSettings(), patch || {});
    try { window.localStorage.setItem(ASSISTANT_SETTINGS_KEY, JSON.stringify(next)); } catch (e) {}
    updateAssistantSettingsUi();
  }

  /** 改图只在「设置里打开」且「当前身份能改这个项目的流程图」时才发给服务器；服务器还会再核一次。 */
  function assistantEditOn() {
    return assistantSettings().edit && canEditProject("edit_flow");
  }

  function updateAssistantSettingsUi() {
    var settings = assistantSettings();
    var allowed = canEditProject("edit_flow");
    var row = $("#assistant-edit-row");
    var toggle = $("#assistant-edit-toggle");
    var hint = $("#assistant-edit-hint");
    var style = $("#assistant-style");
    var input = $("#assistant-input");
    var badge = $("#assistant-mode-badge");
    if (toggle) {
      toggle.checked = settings.edit && allowed;
      toggle.disabled = !allowed;
    }
    if (row) row.title = allowed ? "" : permDeniedReason("edit_flow", "改流程图");
    if (hint) {
      hint.textContent = allowed
        ? "打开后，助手可以对当前流程提出修改提案，并在需要时向你出选择题。助手不保存、不激活、不改配置；提案由你逐条接受，再自己点保存。"
        : permDeniedReason("edit_flow", "改流程图") + "，所以不能使用改图。";
    }
    if (style) style.value = settings.style;
    var on = settings.edit && allowed;
    if (badge) badge.hidden = !on;
    if (input) {
      input.placeholder = on
        ? "说明要改什么，例如：把等开门的超时改成 90 秒"
        : "问这张图、某个功能块，或一次失败";
    }
  }

  function initAssistantSettings() {
    var toggle = $("#assistant-edit-toggle");
    var style = $("#assistant-style");
    var api = $("#btn-assistant-api");
    if (toggle) toggle.addEventListener("change", function () { saveAssistantSettings({ edit: toggle.checked }); });
    if (style) style.addEventListener("change", function () { saveAssistantSettings({ style: style.value }); });
    if (api) api.addEventListener("click", openAssistantApiConfig);
    updateAssistantSettingsUi();
  }

  function assistantApiRow(label, control) {
    var wrap = document.createElement("label");
    wrap.className = "assistant-api-row";
    var title = document.createElement("span");
    title.textContent = label;
    wrap.appendChild(title);
    wrap.appendChild(control);
    return wrap;
  }

  function assistantApiInput(value, kind) {
    var input = document.createElement("input");
    input.type = kind || "text";
    input.value = value == null ? "" : String(value);
    return input;
  }

  function assistantApiSelect(value, options) {
    var select = document.createElement("select");
    options.forEach(function (item) {
      var opt = document.createElement("option");
      opt.value = item[0];
      opt.textContent = item[1];
      select.appendChild(opt);
    });
    select.value = value || options[0][0];
    return select;
  }

  /** 维护者在这里改接口、模型和密钥。密钥提交后不再显示，环境变量优先于文件里的密钥。 */
  function openAssistantApiConfig() {
    api("/api/assistant/settings").then(function (res) {
      var form = document.createElement("div");
      form.className = "assistant-api-form";
      if (!res.can_edit) {
        var denied = document.createElement("p");
        denied.textContent = res.message || "只有维护者能查看和修改助手的接口配置。";
        form.appendChild(denied);
        showModal({ title: "助手接口配置", content: form, buttons: [{ text: "关闭" }] });
        return;
      }
      var enabled = document.createElement("input");
      enabled.type = "checkbox";
      enabled.checked = !!res.enabled;
      var provider = assistantApiSelect(res.provider, [
        ["ark", "火山方舟（豆包、Kimi）"],
        ["openai", "OpenAI 兼容接口"],
        ["anthropic", "Claude"],
      ]);
      var baseUrl = assistantApiInput(res.base_url);
      baseUrl.placeholder = "https://ark.cn-beijing.volces.com/api/v3";
      var model = assistantApiInput(res.model);
      model.placeholder = "接入点编号，例如 ep-……";
      var keyEnv = assistantApiInput(res.api_key_env || "ARK_API_KEY");
      var key = assistantApiInput("", "password");
      key.autocomplete = "new-password";
      key.placeholder = res.api_key_saved ? "已保存在本机，留空表示不修改" : "留空则只用环境变量";
      var clearKey = document.createElement("input");
      clearKey.type = "checkbox";
      var runtime = assistantApiSelect(res.runtime, [
        ["minimal", "自写循环（日常用这个）"],
        ["agents_sdk", "OpenAI Agents SDK（只用于对比）"],
        ["pydantic_ai", "PydanticAI（只用于对比）"],
      ]);
      var routing = document.createElement("input");
      routing.type = "checkbox";
      routing.checked = !!res.routing_enabled;
      var slots = res.routing_models || {};
      var slotInputs = {};
      ["router", "simple", "normal", "hard"].forEach(function (name) {
        slotInputs[name] = assistantApiInput(slots[name] || "");
        slotInputs[name].placeholder = "不填就用上面的模型";
      });
      var timeout = assistantApiInput(res.request_timeout_seconds, "number");
      var editTier = assistantApiSelect(res.edit_tier || "normal", [
        ["simple", "simple（简单档）"],
        ["normal", "normal（常规档）"],
        ["hard", "hard（难档）"],
      ]);
      var editTimeout = assistantApiInput(res.edit_turn_timeout_seconds, "number");
      var askTimeout = assistantApiInput(res.ask_timeout_seconds, "number");

      var source = document.createElement("p");
      source.className = "assistant-api-note";
      if (res.key_source === "file") {
        source.textContent = "本机配置文件里保存了密钥，不在仓库中，这里不回显。启动助手的终端里如果 export 了上面那个环境变量，以环境变量为准。";
      } else {
        source.textContent = "配置文件里没有密钥。可以填在下面，或在启动助手的终端里 export 上面那个环境变量。密钥不会回显。";
      }
      form.appendChild(source);
      form.appendChild(assistantApiRow("启用助手", enabled));
      form.appendChild(assistantApiRow("提供方", provider));
      form.appendChild(assistantApiRow("接口地址", baseUrl));
      form.appendChild(assistantApiRow("模型 / 接入点", model));
      form.appendChild(assistantApiRow("密钥环境变量名", keyEnv));
      form.appendChild(assistantApiRow("密钥", key));
      if (res.api_key_saved) form.appendChild(assistantApiRow("清除文件里的密钥", clearKey));
      form.appendChild(assistantApiRow("运行时", runtime));
      form.appendChild(assistantApiRow("按难度换模型", routing));
      form.appendChild(assistantApiRow("判断难度用", slotInputs.router));
      form.appendChild(assistantApiRow("简单题", slotInputs.simple));
      form.appendChild(assistantApiRow("常规题", slotInputs.normal));
      form.appendChild(assistantApiRow("难题", slotInputs.hard));
      form.appendChild(assistantApiRow("单次请求超时（秒）", timeout));
      form.appendChild(assistantApiRow("改图使用的档", editTier));
      form.appendChild(assistantApiRow("改图整轮超时（秒）", editTimeout));
      form.appendChild(assistantApiRow("选择题等待（秒）", askTimeout));
      var error = document.createElement("p");
      error.className = "assistant-api-error";
      form.appendChild(error);

      showModal({
        title: "助手接口配置",
        className: "assistant-api-modal",
        wide: true,
        content: form,
        buttons: [
          {
            text: "保存", primary: true, keepOpen: true,
            action: function (close) {
              error.textContent = "正在保存……";
              api("/api/assistant/settings", "POST", {
                enabled: enabled.checked,
                provider: provider.value,
                base_url: baseUrl.value.trim(),
                model: model.value.trim(),
                api_key_env: keyEnv.value.trim(),
                api_key: key.value,
                clear_api_key: clearKey.checked,
                runtime: runtime.value,
                routing_enabled: routing.checked,
                routing_models: {
                  router: slotInputs.router.value.trim(),
                  simple: slotInputs.simple.value.trim(),
                  normal: slotInputs.normal.value.trim(),
                  hard: slotInputs.hard.value.trim(),
                },
                request_timeout_seconds: Number(timeout.value),
                edit_tier: editTier.value,
                edit_turn_timeout_seconds: Number(editTimeout.value),
                ask_timeout_seconds: Number(askTimeout.value),
              }).then(function (saved) {
                if (!saved || saved.success === false) {
                  error.textContent = (saved && saved.message) || "没有保存";
                  return;
                }
                log("助手接口配置已保存。下一条提问就会用新的接口和模型。写在文件里的密钥也马上生效；写在环境变量里的要重启助手进程。", "success");
                refreshAssistantStatus();
                close();
              }).catch(function (e) {
                error.textContent = e.message || "没有保存";
              });
            },
          },
          { text: "取消" },
        ],
      });
    }).catch(function (e) {
      log("读取接口配置失败: " + (e.message || ""), "failure");
    });
  }

  /** 最近 6 轮问答，给改图回合接上上下文。每条在服务器端再截短。 */
  function assistantHistoryForServer() {
    var out = [];
    assistantTurns(state.project, state.flowId).slice(-6).forEach(function (turn) {
      if (turn.question) out.push({ role: "user", content: turn.question });
      if (turn.answer) out.push({ role: "assistant", content: turn.answer });
    });
    return out;
  }

  function closeOpenCards(body, note) {
    (body.openCards || []).forEach(function (entry) { entry.close(note); });
    body.openCards = [];
  }

  /** 助手的选择题。回答发回助手，助手才继续往下做（阻塞式）。 */
  function renderQuestionCard(body, ev) {
    var card = document.createElement("div");
    card.className = "assistant-card assistant-question-card";
    var title = document.createElement("div");
    title.className = "card-title";
    title.textContent = ev.question || "";
    card.appendChild(title);
    if (ev.why) {
      var why = document.createElement("div");
      why.className = "card-why";
      why.textContent = ev.why;
      card.appendChild(why);
    }
    var list = document.createElement("div");
    list.className = "card-options";
    var status = document.createElement("div");
    status.className = "card-status";
    var controls = [];
    var finished = false;

    function lock(disabled) { controls.forEach(function (el) { el.disabled = disabled; }); }
    function settle(text) {
      finished = true;
      list.remove();
      if (other) other.remove();
      status.textContent = text;
    }
    function submit(value, text, label) {
      if (finished) return;
      lock(true);
      status.textContent = "已发送，助手继续处理……";
      api("/api/assistant/answer", "POST", {
        session_id: ev.session_id || state.assistantSession,
        question_id: ev.id,
        value: value,
        text: text || "",
      }).then(function (res) {
        if (res && res.success) {
          settle("你的回答：" + (label || text || value));
          body.openCards = body.openCards.filter(function (entry) { return entry.card !== card; });
        } else {
          status.textContent = (res && res.message) || "回答没有送到助手";
          lock(false);
        }
      }).catch(function (e) {
        status.textContent = e.message || "回答没有送到助手";
        lock(false);
      });
    }

    (ev.options || []).forEach(function (option) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "card-option" + (option.recommended ? " recommended" : "");
      var label = document.createElement("span");
      label.className = "option-label";
      label.textContent = option.label + (option.recommended ? "（推荐）" : "");
      btn.appendChild(label);
      if (option.detail) {
        var detail = document.createElement("span");
        detail.className = "option-detail";
        detail.textContent = option.detail;
        btn.appendChild(detail);
      }
      btn.addEventListener("click", function () { submit(option.value, "", option.label); });
      controls.push(btn);
      list.appendChild(btn);
    });
    card.appendChild(list);

    var other = null;
    if (ev.allow_other !== false) {
      other = document.createElement("div");
      other.className = "card-other";
      var input = document.createElement("input");
      input.type = "text";
      input.placeholder = "都不合适，自己写";
      var send = document.createElement("button");
      send.type = "button";
      send.textContent = "提交";
      send.addEventListener("click", function () {
        var text = input.value.trim();
        if (text) submit(text, text, text);
      });
      other.appendChild(input);
      other.appendChild(send);
      controls.push(input, send);
      card.appendChild(other);
    }
    card.appendChild(status);
    body.extrasEl.appendChild(card);
    body.openCards.push({
      card: card,
      close: function (note) { if (!finished) settle(note || "这道题已经结束。"); },
    });
    var logEl = $("#assistant-log");
    if (logEl) logEl.scrollTop = logEl.scrollHeight;
  }

  /** 助手交来的提案：在聊天里放一张摘要卡，同时装到画布上方的提案栏，由用户逐条接受。 */
  function receiveProposal(body, data) {
    if (!data || !Array.isArray(data.ops)) return;
    var card = document.createElement("div");
    card.className = "assistant-card assistant-proposal-card";
    var title = document.createElement("div");
    title.className = "card-title";
    title.textContent = "修改提案：" + (data.summary || "");
    var meta = document.createElement("div");
    meta.className = "card-why";
    var pending = (data.review_items || []).length;
    meta.textContent = data.ops.length + " 条改动"
      + (pending ? "，其中 " + pending + " 个值没有出处，接受后会记入「待核对」" : "，每个现场数值都有出处")
      + "。接受后还要自己点保存。";
    var show = document.createElement("button");
    show.type = "button";
    show.textContent = "在画布上查看";
    function load() {
      if (data.flow_id && data.flow_id !== state.flowId) {
        log("这份提案是给流程「" + data.flow_id + "」的，先切换过去。", "failure");
        return;
      }
      state.proposal = {
        base_hash: data.base_hash || "",
        summary: data.summary || "",
        ops: JSON.parse(JSON.stringify(data.ops)),
        review_items: JSON.parse(JSON.stringify(data.review_items || [])),
        session_id: data.session_id || "",
        checkHash: true,
        previewGraph: null,
        marks: {},
      };
      refreshProposalPreview();
    }
    show.addEventListener("click", load);
    card.appendChild(title);
    card.appendChild(meta);
    card.appendChild(show);
    body.extrasEl.appendChild(card);
    load();
  }

  function cancelAssistant() {
    if (state.assistantAbort) {
      try { state.assistantAbort.abort(); } catch (e) {}
    }
    if (!state.assistantSession) return;
    fetch("/api/assistant/cancel", {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ session_id: state.assistantSession }),
    }).catch(function () {});
  }

  function showAssistantThinking(el, text) {
    var mark = el.querySelector(".assistant-thinking");
    if (!text) {
      if (mark) mark.remove();
      return;
    }
    if (!mark) {
      mark = document.createElement("div");
      mark.className = "assistant-thinking";
      el.appendChild(mark);
    }
    mark.textContent = text;
  }

  function sendAssistant(message, opts) {
    setSideTab("assistant");
    var settings = assistantSettings();
    var editTurn = !(opts && opts.intent === "explain") && assistantEditOn();
    var history = editTurn ? assistantHistoryForServer() : [];   // 要在记入这一轮之前取
    var answerEl = appendAssistantTurn(message);
    var collected = "";
    var abortCtl = (typeof AbortController !== "undefined") ? new AbortController() : null;
    state.assistantAbort = abortCtl;
    $("#btn-assistant-cancel").hidden = false;
    var opts = {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        project: state.project,
        flow_id: state.flowId,
        graph: currentGraphPayload(),
        message: message,
        mode: settings.style,
        intent: editTurn ? "edit" : "explain",
        history: history,
        recent_error: state.lastCheckError || "",
        selected_node_id: state.selectedNodeId || "",
      }),
    };
    if (abortCtl) opts.signal = abortCtl.signal;
    fetch("/api/assistant/chat", opts).then(function (resp) {
      var ctype = resp.headers.get("Content-Type") || "";
      if (ctype.indexOf("ndjson") === -1) {
        return resp.json().then(function (res) {
          throw new Error(res.message || "助手没有返回");
        });
      }
      var reader = resp.body.getReader();
      var decoder = new TextDecoder();
      var buf = "";
      function pump() {
        return reader.read().then(function (chunk) {
          if (chunk.done) return;
          buf += decoder.decode(chunk.value, { stream: true });
          var lines = buf.split("\n");
          buf = lines.pop();
          lines.forEach(function (line) {
            line = line.trim();
            if (!line) return;
            var ev;
            try { ev = JSON.parse(line); } catch (e) { return; }
            if (ev.type === "session") state.assistantSession = ev.session_id || "";
            if (ev.type === "status") {
              showAssistantThinking(answerEl, ev.text || "");
            }
            if (ev.type === "delta") {
              showAssistantThinking(answerEl, "");
              collected += ev.text || "";
              linkifyAnswer(answerEl.textEl, collected);
              answerEl.persistAnswer(collected);
            }
            if (ev.type === "done" && ev.text && !collected) {
              collected = ev.text;
              linkifyAnswer(answerEl.textEl, collected);
              answerEl.persistAnswer(collected);
            }
            if (ev.type === "question") {
              showAssistantThinking(answerEl, "");
              renderQuestionCard(answerEl, ev);
            }
            if (ev.type === "question_closed") closeOpenCards(answerEl, "助手没有等到你的回答，已经继续。");
            if (ev.type === "proposal") receiveProposal(answerEl, ev.proposal);
            if (ev.type === "error") throw new Error(ev.message || "助手出错");
          });
          return pump();
        });
      }
      return pump();
    }).catch(function (e) {
      var aborted = e && (e.name === "AbortError");
      if (!aborted) {
        answerEl.textEl.textContent = e.message || "助手请求失败";
        answerEl.persistAnswer(answerEl.textEl.textContent);
      } else if (collected) {
        answerEl.persistAnswer(collected);
      }
    }).then(function () {
      closeOpenCards(answerEl, "这一轮已经结束。");
      showAssistantThinking(answerEl, "");
      $("#btn-assistant-cancel").hidden = true;
      state.assistantAbort = null;
    });
  }

  function validateFlow() {
    api(projectBase() + "/flows/" + encodeURIComponent(state.flowId || "tmp") + "/validate", "POST", {
      graph: currentGraphPayload(),
      subflows: state.draftSubflows,
    }).then(function (res) {
      if (res.success) {
        log("校验通过，流程图结构正确", "success");
        setStatus("校验通过", "ok");
      } else {
        (res.errors || []).forEach(function (e) { log("校验错误: " + e, "failure"); });
        state.lastCheckError = (res.errors || []).join("\n");
        setStatus("校验未通过（" + (res.errors || []).length + " 个问题）", "error");
      }
    });
  }

  function applyTraceRecord(rec) {
    if (!rec) return;
    var node = findNode(rec.node_id);
    if (node) {
      node._runStatus = rec.status === "running" ? "running" : (rec.status === "success" ? "success" : "failed");
      renderCanvas();
    }
    log("[" + rec.type + "] " + rec.label + " -> " + rec.status + (rec.message ? " (" + rec.message + ")" : ""),
        rec.status === "failed" ? "failure" : (rec.status === "success" ? "success" : "info"));
  }

  function setDryRunButton(running) {
    var btn = $("#btn-dryrun");
    if (!btn) return;
    btn.textContent = running ? "■ 取消" : "▶ 演练";
    btn.title = running
      ? "停止当前演练"
      : "用 mock 机器人跑一遍，不会影响生产机器人";
    if (running) btn.classList.add("danger");
    else btn.classList.remove("danger");
  }

  function cancelDryRun() {
    if (!state.dryrunActive) return;
    log("正在取消演练…", "info");
    setStatus("正在取消演练…");
    if (state.dryrunAbort && typeof state.dryrunAbort.abort === "function") {
      try { state.dryrunAbort.abort(); } catch (e) {}
    }
    fetch("/api/dryrun/cancel", {
      method: "POST", cache: "no-store", headers: authHeaders(),
    }).catch(function () {});
  }

  function finishDryRun(dryrun) {
    if (!state.dryrunActive) return;
    state.dryrunActive = false;
    state.dryrunAbort = null;
    setDryRunButton(false);
    dryrun = dryrun || {};
    if (!dryrun.success) {
      state.graph.nodes.forEach(function (n) {
        if (n._runStatus === "running") n._runStatus = "failed";
      });
      renderCanvas();
    }
    var stopped = dryrun.status === "stopped" || dryrun.status === "cancelled";
    if (!dryrun.success) state.lastCheckError = dryrun.message || "";
    setStatus("演练结束: " + (dryrun.status || "unknown"), dryrun.success ? "ok" : "error");
    log(
      "演练结束: status=" + dryrun.status + " message=" + dryrun.message,
      stopped ? "info" : (dryrun.success ? "success" : "failure")
    );
  }

  function readDryRunStream(resp) {
    var reader = resp.body.getReader();
    var decoder = new TextDecoder();
    var buf = "";
    var finished = false;

    function handleLine(line) {
      line = (line || "").trim();
      if (!line) return;
      var ev;
      try { ev = JSON.parse(line); } catch (e) {
        log("演练流解析失败: " + line, "failure");
        return;
      }
      if (ev.type === "node") {
        applyTraceRecord(ev.record);
      } else if (ev.type === "done") {
        finished = true;
        finishDryRun(ev.dryrun);
      }
    }

    function pump() {
      return reader.read().then(function (chunk) {
        if (chunk.done) {
          if (buf) handleLine(buf);
          if (!finished) {
            finishDryRun({ success: false, status: "stopped", message: "演练已结束（连接关闭）" });
          }
          return;
        }
        buf += decoder.decode(chunk.value, { stream: true });
        var parts = buf.split("\n");
        buf = parts.pop();
        parts.forEach(handleLine);
        return pump();
      });
    }
    return pump();
  }

  function normalizeDryrunPayload(parsed) {
    if (Array.isArray(parsed)) return { jobs: parsed };
    if (parsed && typeof parsed === "object" && parsed.cmd_type &&
        ("params" in parsed || "extra" in parsed)) {
      var data = {};
      var p = parsed.params;
      var extra = (parsed.extra && typeof parsed.extra === "object") ? parsed.extra : {};
      if (Array.isArray(p)) data.jobs = p;
      else if (p && typeof p === "object") {
        Object.keys(p).forEach(function (k) { data[k] = p[k]; });
      }
      Object.keys(extra).forEach(function (k) {
        if (data[k] === undefined) data[k] = extra[k];
      });
      return data;
    }
    return (parsed && typeof parsed === "object") ? parsed : {};
  }

  function waitCommandNodes() {
    return (state.graph.nodes || []).filter(function (n) { return n.type === "wait_for_command"; });
  }

  function startDryRun(signals, timeoutSec) {
    if (state.dryrunActive) {
      cancelDryRun();
      return;
    }
    state.dryrunActive = true;
    setDryRunButton(true);
    setStatus("演练中…（再点「取消」可提前结束）");
    log("开始演练…", "info");
    (signals || []).forEach(function (s) {
      log("演练注入 " + s.event + " " + JSON.stringify(s.data), "info");
    });
    state.graph.nodes.forEach(function (n) { n._runStatus = null; });
    renderCanvas();

    var abortCtl = (typeof AbortController !== "undefined") ? new AbortController() : null;
    state.dryrunAbort = abortCtl;
    var url = projectBase() + "/flows/" + encodeURIComponent(state.flowId || "tmp") + "/dryrun";
    var opts = {
      method: "POST",
      headers: authHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({
        graph: currentGraphPayload(),
        timeout: timeoutSec || 60,
        signals: signals || [],
        subflows: state.draftSubflows || {},
      }),
    };
    if (abortCtl) opts.signal = abortCtl.signal;
    fetch(url, opts).then(function (resp) {
      var ctype = (resp.headers.get("Content-Type") || "");
      if (ctype.indexOf("ndjson") !== -1) {
        return readDryRunStream(resp);
      }
      return resp.json().then(function (res) {
        if (!res.success) {
          setStatus("演练请求失败", "error");
          log("演练请求失败: " + res.message, "failure");
          (res.errors || []).forEach(function (e) { log("  - " + e, "failure"); });
          finishDryRun({ success: false, status: "error", message: res.message || "演练请求失败" });
          return;
        }
        (res.dryrun.trace || []).forEach(applyTraceRecord);
        finishDryRun(res.dryrun);
      });
    }).catch(function (e) {
      var aborted = e && (e.name === "AbortError" || (String(e.message || "").indexOf("abort") >= 0));
      if (aborted) {
        finishDryRun({ success: false, status: "stopped", message: "演练已取消" });
        return;
      }
      setStatus("演练请求异常", "error");
      log("演练请求异常: " + e.message, "failure");
      finishDryRun({ success: false, status: "error", message: e.message || "演练请求异常" });
    });
  }

  function doDryRun() {
    if (state.dryrunActive) {
      cancelDryRun();
      return;
    }
    var waits = waitCommandNodes();
    if (!waits.length) {
      startDryRun([], 60);
      return;
    }

    var content = document.createElement("div");
    content.className = "dryrun-inputs";
    var hint = document.createElement("p");
    hint.className = "hint";
    hint.textContent = "改下面的 JSON 就能换演练场景（货架格、零件种类/数量等）。" +
      "也可以直接粘贴 test_commands 里的整包命令。开始后会写回对应等待节点，记得保存流程。";
    content.appendChild(hint);

    var editors = [];
    waits.forEach(function (node) {
      var eventName = (node.params && node.params.event_name) || "";
      var block = document.createElement("div");
      block.className = "dryrun-signal";
      var title = document.createElement("div");
      title.className = "palette-category";
      title.textContent = (node.label || node.id) + "  ←  " + (eventName || "（未填命令名）");
      block.appendChild(title);
      var ta = document.createElement("textarea");
      ta.className = "dryrun-payload";
      var seed = (node.params && node.params.dryrun_params != null) ? node.params.dryrun_params : {};
      ta.value = (typeof seed === "string") ? seed : JSON.stringify(seed, null, 2);
      block.appendChild(ta);
      content.appendChild(block);
      editors.push({ node: node, eventName: eventName, textarea: ta });
    });

    var timeoutRow = document.createElement("div");
    timeoutRow.className = "field-row";
    var timeoutLabel = document.createElement("label");
    timeoutLabel.textContent = "演练上限（秒）";
    timeoutRow.appendChild(timeoutLabel);
    var timeoutInput = document.createElement("input");
    timeoutInput.type = "number";
    timeoutInput.value = "60";
    timeoutInput.min = "5";
    timeoutRow.appendChild(timeoutInput);
    content.appendChild(timeoutRow);

    var errBox = document.createElement("div");
    errBox.className = "pose-errors";
    content.appendChild(errBox);

    showModal({
      title: "演练输入",
      wide: true,
      content: content,
      buttons: [
        { text: "取消" },
        {
          text: "开始演练",
          primary: true,
          keepOpen: true,
          action: function (close) {
            errBox.textContent = "";
            var signals = [];
            for (var i = 0; i < editors.length; i++) {
              var ed = editors[i];
              if (!ed.eventName) {
                errBox.textContent = "节点「" + (ed.node.label || ed.node.id) + "」未填写等待的命令";
                return;
              }
              var parsed;
              try {
                parsed = ed.textarea.value.trim() ? JSON.parse(ed.textarea.value) : {};
              } catch (e) {
                errBox.textContent = "「" + (ed.node.label || ed.eventName) + "」JSON 无效: " + e.message;
                return;
              }
              signals.push({
                event: ed.eventName,
                data: normalizeDryrunPayload(parsed),
                node: ed.node,
              });
            }
            captureUndo();
            for (var j = 0; j < signals.length; j++) {
              var item = signals[j];
              item.node.params = item.node.params || {};
              item.node.params.dryrun_params = item.data;
            }
            markDirty();
            var timeoutSec = Number(timeoutInput.value);
            if (!timeoutSec || timeoutSec < 5) timeoutSec = 60;
            close();
            startDryRun(signals.map(function (item) {
              return { event: item.event, data: item.data };
            }), timeoutSec);
          },
        },
      ],
    });
  }

  // ── 9. 导航点位编辑 / 当前导航位姿 ─────────────────────────────────────────
  //
  // 点位坐标存在 robot_config.json 的 navigation_poses.<项目> 段里，原本只能手改
  // 文件。这里做成表格，每行一个点位，坐标用 JSON 数组填写，支持新增/删除。
  // 格式与 infrastructure/pose_loader.py 的校验规则一致：
  //   [[x,y,z,qx,qy,qz,qw]]              单段（走一个点）
  //   [[...],[...]]                      多段（途经点，按顺序走）
  //
  // 当前导航位姿放在点位弹窗顶部单独一块（读取按钮 + 只读坐标），不混进每一行。

  function openPoseEditor() {
    api(projectBase() + "/poses").then(function (res) {
      if (!res.success) {
        log("读取点位失败: " + res.message, "failure");
        return;
      }
      buildPoseEditor(res.poses || {}, res.path);
    }).catch(function (e) {
      log("读取点位异常: " + e.message, "failure");
    });
  }

  function buildPoseEditor(poses, path) {
    var content = document.createElement("div");

    var live = document.createElement("div");
    live.className = "live-pose-panel";
    var liveTitle = document.createElement("div");
    liveTitle.className = "palette-category";
    liveTitle.textContent = "当前导航位姿";
    live.appendChild(liveTitle);
    var liveHint = document.createElement("p");
    liveHint.className = "hint";
    liveHint.textContent = "订阅 /zj_humanoid/navigation/odom_info，只显示、不写入下面的点位表。导航未开时读不到。";
    live.appendChild(liveHint);
    var liveRow = document.createElement("div");
    liveRow.className = "live-pose-toolbar";
    var liveRobotLabel = document.createElement("label");
    liveRobotLabel.className = "live-pose-robot";
    liveRobotLabel.textContent = "机器人：";
    var liveRobotSel = document.createElement("select");
    var robotIds = robotChoices();
    if (!robotIds.length) robotIds = ["robot_a"];
    robotIds.forEach(function (rid) {
      var o = document.createElement("option");
      o.value = rid; o.textContent = rid;
      liveRobotSel.appendChild(o);
    });
    if (state.poseRobot && robotIds.indexOf(state.poseRobot) >= 0) liveRobotSel.value = state.poseRobot;
    liveRobotSel.addEventListener("change", function () { state.poseRobot = liveRobotSel.value; });
    liveRobotLabel.appendChild(liveRobotSel);
    liveRow.appendChild(liveRobotLabel);
    var liveBtn = document.createElement("button");
    liveBtn.className = "primary";
    liveBtn.textContent = "读取当前位置";
    liveRow.appendChild(liveBtn);
    var liveStatus = document.createElement("span");
    liveStatus.className = "hint";
    liveRow.appendChild(liveStatus);
    live.appendChild(liveRow);
    var liveDisplay = document.createElement("textarea");
    liveDisplay.className = "live-pose-coord";
    liveDisplay.rows = 2;
    liveDisplay.readOnly = true;
    liveDisplay.placeholder = "尚未读取";
    live.appendChild(liveDisplay);
    liveBtn.addEventListener("click", function () {
      liveBtn.disabled = true;
      liveStatus.textContent = "读取 " + liveRobotSel.value + " 中…";
      api(projectBase() + "/current-pose?robot_id=" + encodeURIComponent(liveRobotSel.value)).then(function (res) {
        liveBtn.disabled = false;
        if (!res.success) {
          liveStatus.textContent = res.message || "读取失败";
          log("读取当前位姿失败: " + (res.message || ""), "failure");
          return;
        }
        liveDisplay.value = JSON.stringify(res.pose);
        liveStatus.textContent = (res.robot_id || "") + (res.host ? "  " + res.host : "");
        log("当前导航位姿 " + liveDisplay.value, "success");
      }).catch(function (e) {
        liveBtn.disabled = false;
        liveStatus.textContent = e.message;
        log("读取当前位姿异常: " + e.message, "failure");
      });
    });
    content.appendChild(live);

    var tip = document.createElement("p");
    tip.className = "hint";
    tip.textContent = "配置文件: " + path +
      "　坐标格式 [[x,y,z,qx,qy,qz,qw]]，多段途经点就写多个数组。";
    content.appendChild(tip);

    var list = document.createElement("div");
    list.className = "pose-list";
    content.appendChild(list);

    function addRow(name, value) {
      var row = document.createElement("div");
      row.className = "pose-row";

      var nameInput = document.createElement("input");
      nameInput.type = "text";
      nameInput.className = "pose-name";
      nameInput.value = name || "";
      nameInput.placeholder = "点位名";
      row.appendChild(nameInput);

      var coordInput = document.createElement("textarea");
      coordInput.className = "pose-coord";
      coordInput.rows = 1;
      coordInput.value = JSON.stringify(value === undefined ? [[0, 0, 0, 0, 0, 0, 1]] : value);
      row.appendChild(coordInput);

      var del = document.createElement("button");
      del.textContent = "删除";
      del.addEventListener("click", function () { list.removeChild(row); });
      row.appendChild(del);

      list.appendChild(row);
      return row;
    }

    Object.keys(poses).sort().forEach(function (name) { addRow(name, poses[name]); });

    var addBtn = document.createElement("button");
    addBtn.textContent = "＋ 新增点位";
    addBtn.addEventListener("click", function () {
      addRow("", undefined).querySelector(".pose-name").focus();
    });
    content.appendChild(addBtn);

    var errBox = document.createElement("div");
    errBox.className = "pose-errors";
    content.appendChild(errBox);

    function collect() {
      var out = {}, errs = [];
      $all(".pose-row").forEach(function (row) {
        var name = row.querySelector(".pose-name").value.trim();
        var raw = row.querySelector(".pose-coord").value.trim();
        if (!name && !raw) return;
        if (!name) { errs.push("有一行没填点位名"); return; }
        try {
          out[name] = JSON.parse(raw);
        } catch (e) {
          errs.push("点位 '" + name + "' 的坐标不是合法 JSON");
        }
      });
      return { poses: out, errors: errs };
    }

    showModal({
      title: "导航点位（" + state.project + "）",
      wide: true,
      content: content,
      buttons: [
        {
          text: "💾 保存点位", primary: true, keepOpen: true,
          action: function (close) {
            var got = collect();
            if (got.errors.length) {
              errBox.textContent = got.errors.join("；");
              return;
            }
            api(projectBase() + "/poses", "POST", { poses: got.poses }).then(function (res) {
              if (!res.success) {
                errBox.textContent = (res.errors || [res.message]).join("；");
                return;
              }
              close();
              log("点位已保存 -> " + res.path, "success");
              log(res.message, "info");
              setStatus("点位已保存", "ok");
              // 点位变了，navigate 等节点的"目标点位"下拉框要跟着更新
              refreshNodeTypes();
            }).catch(function (e) {
              errBox.textContent = "保存请求异常: " + e.message;
            });
          },
        },
        { text: "取消", action: null },
      ],
    });
  }

  // ── 10. 真实流程运行控制 ─────────────────────────────────────────────────
  //
  // 「启动」发 START_WORKING：连接机器人、下发地图，完成后随时可收业务命令。
  // 「重置」发 RESET_SYSTEM：清调度记忆并休眠，不是发给机器人的业务动作。
  // 业务命令走模拟 HTTP 发送或外部设备。顶部「▶ 演练」走 mock，不经过这里。

  var runControlCloser = null;

  function openRunControl() {
    lastProjectMismatch = "";
    var shell = document.createElement("div");
    shell.className = "run-shell";

    var main = document.createElement("div");
    main.className = "run-main";

    var head = document.createElement("div");
    head.className = "run-head";
    var title = document.createElement("h4");
    title.textContent = "真实流程运行控制";
    head.appendChild(title);
    var mockSwitch = buildMockSwitch();
    head.appendChild(mockSwitch.root);
    var btnConfig = document.createElement("button");
    btnConfig.type = "button";
    btnConfig.className = "run-head-toggle";
    btnConfig.textContent = "配置文件";
    btnConfig.title = "编辑当前项目的 robot_config.json：机器人连接、点位、PLC 等（带字段注释）。保存后需重置系统或重启 main.py 才生效。";
    btnConfig.addEventListener("click", openRobotConfigEditor);
    head.appendChild(btnConfig);
    var btnToggleConsole = document.createElement("button");
    btnToggleConsole.type = "button";
    btnToggleConsole.className = "run-head-toggle";
    btnToggleConsole.textContent = "主程序输出";
    btnToggleConsole.title = "展开或折叠右侧主程序终端输出。";
    head.appendChild(btnToggleConsole);
    main.appendChild(head);

    var sendPanel = document.createElement("section");
    sendPanel.className = "run-panel send-panel";
    var sendTitle = document.createElement("h5");
    sendTitle.className = "run-panel-title";
    sendTitle.textContent = "模拟 HTTP 发送";
    sendTitle.title = "等同 WCS / curl 打到命令端口";
    sendPanel.appendChild(sendTitle);
    var sendFrame = document.createElement("div");
    sendFrame.className = "run-panel-frame";
    var sendMain = document.createElement("div");
    sendMain.className = "run-panel-main";
    var sendSide = document.createElement("div");
    sendSide.className = "run-panel-side";
    sendFrame.appendChild(sendMain);
    sendFrame.appendChild(sendSide);
    sendPanel.appendChild(sendFrame);
    main.appendChild(sendPanel);

    var statePanel = document.createElement("section");
    statePanel.className = "run-panel state-panel";
    var stateTitle = document.createElement("h5");
    stateTitle.className = "run-panel-title";
    stateTitle.textContent = "机器人状态";
    stateTitle.title = "查询主程序当前任务/流程状态（GET_TASK_STATE）";
    statePanel.appendChild(stateTitle);
    var stateFrame = document.createElement("div");
    stateFrame.className = "run-panel-frame";
    var stateBox = document.createElement("pre");
    stateBox.className = "run-state";
    stateBox.textContent = "查询中…";
    var stateSide = document.createElement("div");
    stateSide.className = "run-panel-side";
    var btnRefresh = document.createElement("button");
    btnRefresh.type = "button";
    btnRefresh.textContent = "状态刷新";
    btnRefresh.title = "向主程序查询当前任务/流程状态（GET_TASK_STATE），不向机器人发业务命令。";
    btnRefresh.addEventListener("click", function () {
      refreshRuntimeState(stateBox);
    });
    stateSide.appendChild(btnRefresh);
    stateFrame.appendChild(stateBox);
    stateFrame.appendChild(stateSide);
    statePanel.appendChild(stateFrame);
    main.appendChild(statePanel);

    var echo = document.createElement("p");
    echo.className = "run-echo";
    echo.textContent = " ";
    main.appendChild(echo);

    var dock = document.createElement("div");
    dock.className = "run-dock";
    var dockPower = document.createElement("div");
    dockPower.className = "run-dock-power";
    var dockFlow = document.createElement("div");
    dockFlow.className = "run-dock-flow";
    var dockInterrupt = document.createElement("div");
    dockInterrupt.className = "run-dock-interrupt";
    var dockClose = document.createElement("div");
    dockClose.className = "run-dock-close";
    dock.appendChild(dockPower);
    dock.appendChild(dockFlow);
    dock.appendChild(dockInterrupt);
    dock.appendChild(dockClose);
    main.appendChild(dock);

    var consoleCol = document.createElement("aside");
    consoleCol.className = "run-console-col";
    var consoleHead = document.createElement("div");
    consoleHead.className = "run-console-head";
    var consoleTitle = document.createElement("strong");
    consoleTitle.textContent = "主程序输出";
    var consoleStatus = document.createElement("span");
    consoleStatus.textContent = "连接中…";
    consoleHead.appendChild(consoleTitle);
    consoleHead.appendChild(consoleStatus);
    var consoleOut = document.createElement("pre");
    consoleOut.className = "run-console-out";
    consoleCol.appendChild(consoleHead);
    consoleCol.appendChild(consoleOut);

    shell.appendChild(main);
    shell.appendChild(consoleCol);

    var consoleCtl = attachEmbeddedConsole(consoleOut, consoleStatus);
    var closeModal = showModal({
      title: "真实流程运行控制",
      wide: true,
      className: "run-modal",
      content: shell,
      buttons: [],
    });
    var origClose = closeModal;
    closeModal = function () {
      consoleCtl.stop();
      mockSwitch.stop();
      origClose();
      if (runControlCloser === closeModal) runControlCloser = null;
    };
    runControlCloser = closeModal;

    var btnClose = document.createElement("button");
    btnClose.type = "button";
    btnClose.textContent = "关闭";
    btnClose.title = "关闭运行控制面板。";
    btnClose.addEventListener("click", closeModal);
    dockClose.appendChild(btnClose);

    btnToggleConsole.addEventListener("click", function () {
      shell.classList.toggle("console-collapsed");
      btnToggleConsole.textContent = shell.classList.contains("console-collapsed")
        ? "显示输出" : "主程序输出";
    });

    api(projectBase() + "/run-control").then(function (res) {
      if (!res.success) {
        var fail = "加载运行控制失败: " + (res.message || "未知错误");
        setEcho(echo, "✗ " + fail, false);
        log(fail, "failure");
        return;
      }
      renderRunDock(dockPower, dockFlow, dockInterrupt, res.buttons || [], stateBox, echo);
      renderCommandSender(sendMain, sendSide, res.command_templates || [], stateBox, echo);
      if (res.hint) log(res.hint, "info");
      logProjectMismatch(res.config_active_project);
    }).catch(function (e) {
      var fail = "加载运行控制异常: " + e.message;
      setEcho(echo, "✗ " + fail, false);
      log(fail, "failure");
    });

    refreshRuntimeState(stateBox);
  }

  function buildMockSwitch() {
    var label = document.createElement("label");
    label.className = "run-mock-switch";
    label.title = "按配置文件里的本机机器人名和端口启动 mock。端口被占用时启动失败，需要先把配置里的 port 改成空闲端口。机械臂 HTTP mock：http://127.0.0.1:18080/。";

    var input = document.createElement("input");
    input.type = "checkbox";
    var slider = document.createElement("span");
    slider.className = "run-switch-ui";
    var text = document.createElement("span");
    text.className = "run-mock-label";
    text.textContent = "Mock";
    label.appendChild(input);
    label.appendChild(slider);
    label.appendChild(text);

    var stopped = false;
    var busy = false;
    var syncing = false;
    var fromUser = false;

    label.addEventListener("pointerdown", function () { fromUser = true; });
    label.addEventListener("pointerup", function () {
      setTimeout(function () { fromUser = false; }, 0);
    });
    label.addEventListener("pointercancel", function () { fromUser = false; });

    function apply(res) {
      if (!res) return;
      syncing = true;
      input.checked = !!res.running;
      syncing = false;
      label.title = res.message || label.title;
      text.textContent = res.running ? "Mock 开" : "Mock";
    }

    function refresh() {
      if (stopped || busy) return;
      fetch("/api/mock-rosbridge", { cache: "no-store", headers: authHeaders() }).then(function (r) {
        return r.json();
      }).then(apply).catch(function () {});
    }

    input.addEventListener("change", function () {
      if (syncing) return;
      // 启动 / 重置等按钮不是这个开关。没在开关上按下时，不把勾选变化当成用户打开 Mock。
      if (!fromUser) {
        syncing = true;
        input.checked = !input.checked;
        syncing = false;
        return;
      }
      fromUser = false;
      var want = input.checked;
      if (busy) {
        input.checked = !want;
        return;
      }
      busy = true;
      input.disabled = true;
      fetch("/api/mock-rosbridge", {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ enabled: want }),
      }).then(function (r) { return r.json(); }).then(function (res) {
        apply(res);
        if (res && res.success === false && want) {
          showModal({
            title: "Mock 未能启动",
            message: (res && res.message) || "端口被占用，请修改配置文件里的 port 后再试。",
            buttons: [{ text: "知道了", primary: true }],
          });
        }
        if (res && res.message) log(res.message, res.success === false ? "failure" : "info");
      }).catch(function (err) {
        input.checked = !want;
        log("Mock 开关失败: " + err.message, "failure");
      }).then(function () {
        busy = false;
        input.disabled = false;
      });
    });

    refresh();
    var timer = setInterval(refresh, 2500);
    return {
      root: label,
      stop: function () {
        stopped = true;
        clearInterval(timer);
      },
    };
  }

  function stringifyWaypointValue(field, value) {
    if (field.type === "boolean") {
      return value ? "true" : "false";
    }
    if (field.type === "string_list") {
      return (Array.isArray(value) ? value : []).join(", ");
    }
    if (field.type === "json") {
      try { return JSON.stringify(value); } catch (e) { return "[]"; }
    }
    if (value === undefined || value === null) return "";
    return String(value);
  }

  function collectWaypointForm(form) {
    var out = {};
    var errors = [];
    if (!form) return { values: null, errors: errors };
    (form._wpFields || []).forEach(function (field) {
      var el = form.querySelector('[data-wp-key="' + field.key + '"]');
      if (!el) return;
      try {
        if (field.type === "boolean") {
          out[field.key] = !!el.checked;
          return;
        }
        var raw = el.value;
        if (field.type === "number") {
          var n = Number(String(raw).trim());
          if (!isFinite(n)) throw new Error("必须是数字");
          out[field.key] = n;
        } else if (field.type === "string_list") {
          var list = String(raw).split(/[,，\n]+/).map(function (s) {
            return s.trim();
          }).filter(Boolean);
          if (!list.length) throw new Error("至少填一个点位名");
          out[field.key] = list;
        } else if (field.type === "json") {
          var parsed = JSON.parse(String(raw).trim() || "[]");
          if (!Array.isArray(parsed)) throw new Error("必须是 JSON 数组");
          out[field.key] = parsed;
        } else {
          out[field.key] = raw;
        }
      } catch (e) {
        errors.push((field.label || field.key) + ": " + (e.message || e));
      }
    });
    return { values: out, errors: errors };
  }

  function buildWaypointForm(wp) {
    var wrap = document.createElement("div");
    wrap.className = "wp-config";
    wrap._wpFields = wp.schema || [];

    var title = document.createElement("div");
    title.className = "palette-category";
    title.textContent = wp.title || "走廊导航中间点（kaiao_waypoint）";
    wrap.appendChild(title);

    var intro = document.createElement("p");
    intro.className = "hint";
    intro.textContent = (wp.intro || "") + (wp.path ? " 写入：" + wp.path : "");
    wrap.appendChild(intro);

    var lastGroup = "";
    (wp.schema || []).forEach(function (field) {
      if (field.group && field.group !== lastGroup) {
        lastGroup = field.group;
        var g = document.createElement("div");
        g.className = "wp-group-title";
        g.textContent = field.group;
        wrap.appendChild(g);
      }
      var row = document.createElement("div");
      row.className = "wp-field";
      var lab = document.createElement("label");
      lab.textContent = field.label || field.key;
      var input;
      if (field.type === "boolean") {
        lab.textContent = "";
        lab.className = "wp-check";
        input = document.createElement("input");
        input.type = "checkbox";
        input.checked = !!(wp.values || {})[field.key];
        lab.appendChild(input);
        lab.appendChild(document.createTextNode(field.label || field.key));
      } else if (field.type === "json") {
        input = document.createElement("textarea");
        input.rows = 2;
        input.className = "wp-json";
        input.spellcheck = false;
        input.value = stringifyWaypointValue(field, (wp.values || {})[field.key]);
      } else {
        input = document.createElement("input");
        input.type = field.type === "number" ? "number" : "text";
        if (field.type === "number") input.step = "any";
        input.value = stringifyWaypointValue(field, (wp.values || {})[field.key]);
      }
      input.setAttribute("data-wp-key", field.key);
      if (field.type !== "boolean") lab.appendChild(input);
      row.appendChild(lab);
      if (field.comment) {
        var cmt = document.createElement("p");
        cmt.className = "wp-comment";
        cmt.textContent = field.comment;
        row.appendChild(cmt);
      }
      wrap.appendChild(row);
    });
    return wrap;
  }

  /** 工具栏「机器人」：增删改本项目的机器人，只写 robot_config.json 的 robots 段。 */
  function openRobotsDialog() {
    var content = document.createElement("div");
    var pathLine = document.createElement("p");
    pathLine.className = "run-config-path";
    pathLine.textContent = "正在读取机器人配置…";
    content.appendChild(pathLine);
    var editor = buildRobotsEditor();
    content.appendChild(editor.el);
    var errBox = document.createElement("p");
    errBox.className = "pose-errors";
    content.appendChild(errBox);
    var allowed = canEditProject("edit_robot_config");
    var loaded = false;

    showModal({
      title: "机器人",
      wide: true,
      className: "config-modal",
      content: content,
      buttons: [
        {
          text: "保存", primary: true, keepOpen: true,
          title: allowed ? "只写 robot_config.json 的 robots 段，其余配置不动" : "当前身份没有「改机器人配置」权限",
          action: function (close) {
            if (!loaded) { errBox.textContent = "配置还没读取成功，不能保存"; return; }
            var got = editor.collect();
            if (got.errors.length) { errBox.textContent = got.errors.join("；"); return; }
            if (got.robots === null) got.robots = {};
            errBox.textContent = "";
            api(projectBase() + "/robots", "POST", { robots: got.robots }).then(function (res) {
              if (!res.success) {
                errBox.textContent = (res.message || "保存失败") +
                  (res.errors && res.errors.length ? " " + res.errors.join("；") : "");
                return;
              }
              close();
              log("机器人已保存 -> " + res.path, "success");
              log(res.message, "info");
              setStatus("机器人已保存", "ok");
              refreshNodeTypes();   // 节点里 robot_id 下拉框立刻用新列表
            }).catch(function (e) {
              errBox.textContent = "保存请求异常: " + e.message;
            });
          },
        },
        { text: "取消", action: null },
      ],
    });

    api(projectBase() + "/robot-config").then(function (res) {
      if (!res.success) {
        pathLine.textContent = "✗ " + (res.message || "读取失败");
        return;
      }
      pathLine.textContent = (res.exists === false ? "文件尚不存在：" : "当前文件：") + res.path;
      editor.load((res.config || {}).robots || null);
      loaded = true;
    }).catch(function (e) {
      pathLine.textContent = "✗ 读取异常: " + e.message;
    });
  }

  /**
   * 机器人表格：增、删、改 host / port / robot_type / 地图 / 启用。
   * 对应 robot_config.json 的 robots 段；表格里没有的字段（比如以后加的）原样保留。
   */
  function buildRobotsEditor() {
    var el = document.createElement("div");
    el.className = "robots-editor";
    var title = document.createElement("div");
    title.className = "palette-category";
    title.textContent = "机器人（增加 / 删除 / 修改）";
    el.appendChild(title);
    var tip = document.createElement("p");
    tip.className = "hint";
    tip.textContent = "编号（robot_a 之类）就是流程图节点里 robot_id 下拉框的选项。取消「启用」= 不连这台；"
      + "删除 = 从配置里去掉。保存后需「重置系统」或重启主程序才对运行中的调度生效。";
    el.appendChild(tip);

    var head = document.createElement("div");
    head.className = "robot-row robot-head";
    ["编号", "host", "port", "robot_type", "导航地图", "启用", ""].forEach(function (t) {
      var c = document.createElement("span");
      c.textContent = t;
      head.appendChild(c);
    });
    el.appendChild(head);

    var list = document.createElement("div");
    list.className = "robot-list";
    el.appendChild(list);

    var comments = {};
    var hadRobots = false;
    var KNOWN = ["host", "port", "robot_type", "navigation_map", "enabled"];

    function cell(cls, value, placeholder) {
      var input = document.createElement("input");
      input.type = "text";
      input.className = cls;
      input.value = value === undefined || value === null ? "" : value;
      if (placeholder) input.placeholder = placeholder;
      return input;
    }

    function addRow(id, cfg, isNew) {
      cfg = cfg || {};
      var row = document.createElement("div");
      row.className = "robot-row";
      row._extra = {};
      Object.keys(cfg).forEach(function (k) { if (KNOWN.indexOf(k) < 0) row._extra[k] = cfg[k]; });
      row._portIsNumber = typeof cfg.port === "number";

      var idIn = cell("robot-id", id, "robot_a");
      var hostIn = cell("robot-host", cfg.host, "127.0.0.1");
      var portIn = cell("robot-port", cfg.port, "9090");
      var typeIn = cell("robot-type", cfg.robot_type, "同编号");
      var mapIn = cell("robot-map", cfg.navigation_map, "可空");
      // 新增行：robot_type 跟着编号走，直到手动改过它
      var typeFollows = !!isNew;
      typeIn.addEventListener("input", function () { typeFollows = false; });
      idIn.addEventListener("input", function () { if (typeFollows) typeIn.value = idIn.value; });

      var enWrap = document.createElement("label");
      enWrap.className = "robot-enabled";
      var enIn = document.createElement("input");
      enIn.type = "checkbox";
      enIn.checked = cfg.enabled === undefined ? true : !!cfg.enabled;
      enWrap.appendChild(enIn);

      var del = document.createElement("button");
      del.type = "button";
      del.className = "danger";
      del.textContent = "删除";
      del.title = "从配置里去掉这台机器人";
      del.addEventListener("click", function () { list.removeChild(row); });

      [idIn, hostIn, portIn, typeIn, mapIn, enWrap, del].forEach(function (c) { row.appendChild(c); });
      row._f = { id: idIn, host: hostIn, port: portIn, type: typeIn, map: mapIn, enabled: enIn };
      list.appendChild(row);
      return row;
    }

    var addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.textContent = "＋ 添加机器人";
    addBtn.addEventListener("click", function () {
      var used = {};
      Array.prototype.forEach.call(list.children, function (r) { used[r._f.id.value.trim()] = true; });
      var n = 1, rid;
      do { rid = "robot_" + String.fromCharCode(96 + n); n++; } while (used[rid] && n < 27);
      var row = addRow(rid, { host: "127.0.0.1", port: "9090", robot_type: rid, navigation_map: "", enabled: true }, true);
      row._f.id.focus();
      row._f.id.select();
    });
    el.appendChild(addBtn);

    return {
      el: el,
      load: function (robots) {
        list.innerHTML = "";
        comments = {};
        hadRobots = !!robots;
        Object.keys(robots || {}).forEach(function (id) {
          if (id.charAt(0) === "_") { comments[id] = robots[id]; return; }
          addRow(id, robots[id] || {}, false);
        });
      },
      /** 返回 {robots: 对象|null, errors: []}。null 表示原来没有 robots 且表格也是空，不写这一段。 */
      collect: function () {
        var errors = [], out = {}, seen = {};
        Object.keys(comments).forEach(function (k) { out[k] = comments[k]; });
        var rows = Array.prototype.slice.call(list.children);
        rows.forEach(function (row, i) {
          var f = row._f;
          var id = f.id.value.trim();
          var tag = id || ("第 " + (i + 1) + " 行");
          if (!id) { errors.push(tag + ": 编号不能为空"); return; }
          if (!/^[A-Za-z][A-Za-z0-9_\-]{0,31}$/.test(id)) {
            errors.push(id + ": 编号以字母开头，只能含字母/数字/下划线/连字符"); return;
          }
          if (seen[id]) { errors.push(id + ": 编号重复"); return; }
          seen[id] = true;
          var host = f.host.value.trim();
          if (!host) errors.push(id + ": host 不能为空");
          var portText = f.port.value.trim();
          var portNum = Number(portText);
          if (!/^\d+$/.test(portText) || portNum < 1 || portNum > 65535) {
            errors.push(id + ": port 必须是 1-65535 的整数");
          }
          var item = {
            host: host,
            port: row._portIsNumber ? portNum : portText,
            robot_type: f.type.value.trim() || id,
            enabled: f.enabled.checked,
            navigation_map: f.map.value.trim(),
          };
          Object.keys(row._extra).forEach(function (k) { item[k] = row._extra[k]; });
          out[id] = item;
        });
        if (!rows.length && !hadRobots) return { robots: null, errors: errors };
        return { robots: out, errors: errors };
      },
    };
  }

  function openRobotConfigEditor() {
    var content = document.createElement("div");
    var pathLine = document.createElement("p");
    pathLine.className = "run-config-path";
    pathLine.textContent = "正在读取 robot_config.json…";
    content.appendChild(pathLine);

    var hint = document.createElement("p");
    hint.className = "run-hint-line";
    hint.textContent = "保存后正在运行的 main.py 不会立刻生效，需要「重置系统」或重启主程序。";
    content.appendChild(hint);

    var wpHost = document.createElement("div");
    content.appendChild(wpHost);

    var jsonTitle = document.createElement("div");
    jsonTitle.className = "palette-category";
    jsonTitle.textContent = "项目配置 JSON";
    content.appendChild(jsonTitle);

    var ta = document.createElement("textarea");
    ta.className = "run-config-editor";
    ta.spellcheck = false;
    ta.wrap = "off";
    content.appendChild(ta);

    var errBox = document.createElement("p");
    errBox.className = "pose-errors";
    content.appendChild(errBox);

    var wpForm = null;

    showModal({
      title: "配置文件",
      wide: true,
      className: "config-modal",
      content: content,
      buttons: [
        {
          text: "保存", primary: true, keepOpen: true,
          title: "写入磁盘上的 robot_config.json。运行中的主程序需重置或重启后才会用新配置。",
          action: function (close) {
            var cfg;
            try {
              cfg = JSON.parse(ta.value);
            } catch (e) {
              errBox.textContent = "JSON 格式错误: " + e.message;
              return;
            }
            if (!cfg || typeof cfg !== "object" || Array.isArray(cfg)) {
              errBox.textContent = "配置必须是 JSON 对象";
              return;
            }
            var payload = { config: cfg };
            if (wpForm) {
              var got = collectWaypointForm(wpForm);
              if (got.errors.length) {
                errBox.textContent = got.errors.join("；");
                return;
              }
              payload.waypoint = got.values;
            }
            errBox.textContent = "";
            api(projectBase() + "/robot-config", "POST", payload).then(function (res) {
              if (!res.success) {
                errBox.textContent = (res.message || "保存失败") +
                  (res.errors && res.errors.length ? " " + res.errors.join("；") : "");
                return;
              }
              close();
              log("配置已保存 -> " + res.path, "success");
              if (res.waypoint_path && res.waypoint_path !== res.path) {
                log("走廊导航参数 -> " + res.waypoint_path, "success");
              }
              log(res.message, "info");
              setStatus("配置已保存", "ok");
              // flow_services / flow_signals / robots 都是下拉框的来源，保存后立刻重新拉取，
              // 不用刷新页面
              refreshNodeTypes();
            }).catch(function (e) {
              errBox.textContent = "保存请求异常: " + e.message;
            });
          },
        },
        { text: "取消", action: null },
      ],
    });

    api(projectBase() + "/robot-config").then(function (res) {
      if (!res.success) {
        pathLine.textContent = "✗ " + (res.message || "读取失败");
        return;
      }
      var cfgObj = res.config || {};
      if (res.waypoint && res.waypoint.key) {
        cfgObj = Object.assign({}, cfgObj);
        delete cfgObj[res.waypoint.key];
        wpForm = buildWaypointForm(res.waypoint);
        wpHost.appendChild(wpForm);
        ta.classList.add("has-waypoint");
      }
      pathLine.textContent = (res.exists === false ? "文件尚不存在，保存时将创建：" : "当前文件：") + res.path;
      ta.value = formatConfigForEditor(cfgObj, res.text);
    }).catch(function (e) {
      pathLine.textContent = "✗ 读取异常: " + e.message;
    });
  }

  function isCompactNumericArray(value) {
    if (!Array.isArray(value) || !value.length) return false;
    return value.every(function (x) {
      return typeof x === "number" || (
        Array.isArray(x) && x.length && x.every(function (n) { return typeof n === "number"; })
      );
    });
  }

  function formatConfigForEditor(obj, fallbackText) {
    var frozen = {};
    var n = 0;
    function walk(value) {
      if (isCompactNumericArray(value)) {
        var token = "__NUMARR_" + (n++) + "__";
        frozen[token] = JSON.stringify(value);
        return token;
      }
      if (Array.isArray(value)) return value.map(walk);
      if (value && typeof value === "object") {
        var out = {};
        Object.keys(value).forEach(function (k) { out[k] = walk(value[k]); });
        return out;
      }
      return value;
    }
    try {
      var text = JSON.stringify(walk(obj), null, 2);
      Object.keys(frozen).forEach(function (token) {
        text = text.replace('"' + token + '"', frozen[token]);
      });
      return text;
    } catch (e) {
      return fallbackText || "{}";
    }
  }

  function groupOf(btn) {
    if (btn.group) return btn.group;
    if (btn.action === "begin" || btn.action === "reset_system") return "power";
    if (btn.action === "cancel_op" || btn.action === "cancel_nav") return "interrupt";
    return "flow";
  }

  function renderRunDock(powerBox, flowBox, interruptBox, buttons, stateBox, echo) {
    powerBox.innerHTML = "";
    flowBox.innerHTML = "";
    interruptBox.innerHTML = "";
    var hosts = { power: powerBox, flow: flowBox, interrupt: interruptBox };
    (buttons || []).forEach(function (a) {
      var host = hosts[groupOf(a)] || flowBox;
      host.appendChild(makeRunButton(a, stateBox, echo));
    });
  }

  function makeRunButton(a, stateBox, echo) {
    var btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = a.text || a.cmd;
    if (a.danger) btn.className = "danger";
    if (a.hint) btn.title = a.hint;
    if (a.disabled) {
      btn.disabled = true;
      return btn;
    }
    btn.addEventListener("click", function () {
      if (a.confirm) {
        var msg = a.confirm_message || (
          "确定要发送 " + a.cmd + " 吗？\n\n这会作用于真实主程序。"
        );
        if (!window.confirm(msg)) return;
      }
      if (a.command) {
        sendRawCommand(a.command, a.cmd || a.command.cmd_type, stateBox, echo);
      } else {
        sendControl(a.action, a.cmd, stateBox, echo);
      }
    });
    return btn;
  }

  function renderCommandSender(mainHost, sideHost, templates, stateBox, echo) {
    mainHost.innerHTML = "";
    sideHost.innerHTML = "";
    if (!templates || !templates.length) {
      var empty = document.createElement("p");
      empty.className = "run-hint-line";
      empty.textContent = "本项目没有可模拟发送的命令模板。";
      mainHost.appendChild(empty);
      return;
    }

    var row = document.createElement("div");
    row.className = "run-send-row";
    var sel = document.createElement("select");
    templates.forEach(function (t, i) {
      var opt = document.createElement("option");
      opt.value = String(i);
      opt.textContent = t.label + (t.error ? "（加载失败）" : "");
      sel.appendChild(opt);
    });
    row.appendChild(sel);
    mainHost.appendChild(row);

    var ta = document.createElement("textarea");
    ta.spellcheck = false;
    mainHost.appendChild(ta);

    var sendBtn = document.createElement("button");
    sendBtn.type = "button";
    sendBtn.className = "primary";
    sendBtn.textContent = "发送";
    sendBtn.title = "把左侧 JSON 转发到主程序命令端口（8090），等同 WCS / curl。作用于真实调度，不是顶部的演练。";
    sideHost.appendChild(sendBtn);

    function fillTemplate() {
      var t = templates[parseInt(sel.value, 10)];
      if (!t) return;
      if (t.error) {
        ta.value = "";
        setEcho(echo, "✗ 模板加载失败: " + t.error, false);
        return;
      }
      ta.value = JSON.stringify(t.command, null, 2);
    }
    sel.addEventListener("change", fillTemplate);
    fillTemplate();

    sendBtn.addEventListener("click", function () {
      var command;
      try {
        command = JSON.parse(ta.value);
      } catch (e) {
        setEcho(echo, "✗ JSON 格式错误: " + e.message, false);
        return;
      }
      if (!command || !command.cmd_type) {
        setEcho(echo, "✗ 命令缺少 cmd_type", false);
        return;
      }
      if (!window.confirm(
            "确定要发送 " + command.cmd_type + " 吗？\n\n这会作用于真实主程序。")) return;
      sendRawCommand(command, command.cmd_type, stateBox, echo);
    });
  }

  function setEcho(echo, text, ok) {
    if (!echo) return;
    echo.textContent = text;
    echo.className = "run-echo " + (ok ? "ok" : "err");
  }

  function showControlResult(cmdType, res, stateBox, echo) {
    if (!res.success) {
      setEcho(echo, "✗ " + res.message, false);
      log(cmdType + " 失败: " + res.message, "failure");
      return;
    }
    var inner = res.response || {};
    var ok = inner.success !== false;
    var extra = "";
    if (ok && cmdType === "START_WORKING") {
      extra = " 机器人正在连接并初始化，完成后随时可接收业务命令。";
    } else if (ok && cmdType === "RESET_SYSTEM") {
      extra = " 调度侧记忆已清除，系统回到休眠。需再次启动才能收命令。";
    }
    setEcho(echo, cmdType + (ok ? " 已下发。" : " 主程序返回失败。") + extra, ok);
    log(cmdType + " 已下发，主程序返回: " +
        JSON.stringify(inner.message || inner), ok ? "success" : "failure");
    refreshRuntimeState(stateBox);
  }

  function sendControl(action, cmdType, stateBox, echo) {
    setEcho(echo, "正在发送 " + cmdType + " …", true);
    api(projectBase() + "/control/" + action, "POST", {}).then(function (res) {
      showControlResult(cmdType, res, stateBox, echo);
    }).catch(function (e) {
      setEcho(echo, "✗ 请求异常: " + e.message, false);
    });
  }

  function sendRawCommand(command, cmdType, stateBox, echo) {
    setEcho(echo, "正在发送 " + cmdType + " …", true);
    api(projectBase() + "/control/send", "POST", { command: command }).then(function (res) {
      showControlResult(cmdType, res, stateBox, echo);
    }).catch(function (e) {
      setEcho(echo, "✗ 请求异常: " + e.message, false);
    });
  }

  var lastProjectMismatch = "";

  function logProjectMismatch(runtimeProject) {
    if (!runtimeProject || runtimeProject === state.project) {
      lastProjectMismatch = "";
      return;
    }
    var msg =
      "编辑器当前项目是 " + state.project + "，但主程序正在跑 " + runtimeProject +
      "。运行控制发到 8090，会按 " + runtimeProject + " 处理。" +
      "请把 infrastructure/robot_config.json 的 active_project 改成 " + state.project +
      "，然后「重置系统」再「启动」。";
    if (msg === lastProjectMismatch) return;
    lastProjectMismatch = msg;
    log(msg, "failure");
  }

  function refreshRuntimeState(stateBox) {
    stateBox.textContent = "查询中…";
    api(projectBase() + "/runtime-state").then(function (res) {
      stateBox.textContent = res.success
        ? JSON.stringify(res.response, null, 2)
        : "✗ " + res.message;
      var runtime = res.success && res.response && res.response.active_project;
      if (runtime) logProjectMismatch(runtime);
    }).catch(function (e) {
      stateBox.textContent = "✗ 查询异常: " + e.message;
    });
  }

  function attachEmbeddedConsole(outEl, statusEl) {
    var offset = 0;
    var first = true;
    var stopped = false;
    var MAX_CHARS = 400000;

    function setStatus(text) {
      if (statusEl) statusEl.textContent = text;
    }
    var buffer = "";

    function foldCarriageReturns(previous, chunk) {
      var text = previous + chunk;
      var outText = "";
      var line = "";
      for (var i = 0; i < text.length; i++) {
        var ch = text.charAt(i);
        if (ch === "\n") {
          outText += line + "\n";
          line = "";
        } else if (ch === "\r") {
          line = "";
        } else {
          line += ch;
        }
      }
      return outText + line;
    }

    function appendText(text) {
      if (!text) return;
      if (outEl.querySelector(".empty-hint")) {
        buffer = "";
        outEl.textContent = "";
      }
      buffer = foldCarriageReturns(buffer, text);
      if (buffer.length > MAX_CHARS) {
        buffer = buffer.slice(-Math.floor(MAX_CHARS * 0.7));
      }
      outEl.textContent = buffer;
      outEl.scrollTop = outEl.scrollHeight;
    }

    function poll() {
      if (stopped) return;
      var q = first ? "?tail=131072" : ("?after=" + offset);
      fetch("/api/console" + q, { cache: "no-store", headers: authHeaders() }).then(function (resp) {
        return resp.json();
      }).then(function (res) {
        if (stopped) return;
        if (!res.success) {
          setStatus(res.message || "读取失败");
          return;
        }
        if (!res.exists) {
          if (first && !outEl.textContent.trim()) {
            var hint = document.createElement("span");
            hint.className = "empty-hint";
            hint.textContent = res.hint || "还没有主程序控制台日志。请启动 main.py。";
            outEl.appendChild(hint);
          }
          setStatus("等待 main.py…");
          first = false;
          offset = 0;
          return;
        }
        if (typeof res.offset === "number") offset = res.offset;
        if (res.text) appendText(res.text);
        first = false;
        setStatus("实时");
      }).catch(function (e) {
        if (!stopped) setStatus("连接失败: " + e.message);
      });
    }
    poll();
    var timer = setInterval(poll, 1000);
    return {
      stop: function () {
        stopped = true;
        clearInterval(timer);
      },
    };
  }

  // ── 11. 交互式使用说明 ───────────────────────────────────────────────────
  //
  // 线框高亮真实界面，按「从建图到演练再到运行控制」带路。不改用户正在编辑的流程。
  // 首次打开自动弹出一次；工具栏「使用说明」随时可再走一遍。

  var GUIDE_STORAGE_KEY = "flow_editor_guide_done";
  var tour = null;          // { root, step, onKey, onReflow }
  var tourAutoTried = false;

  function guideSteps() {
    return [
      {
        phase: 0,
        title: "欢迎使用流程编辑器",
        body: [
          "软件按「画流程图 → 先演练 → 再给主程序跑」来用。下面会用线框标出每个区域，按下一步跟着走即可。",
          "演练会自动接 mock 机器人，不会动真机。运行控制连的是主程序；新手请打开里面的 Mock 开关代替真机器人。"
        ],
        welcome: true
      },
      {
        phase: 0,
        title: "先选项目和流程",
        body: [
          "「项目」对应一套现场任务，可选项就是下拉框里的那些，不同项目的节点种类和命令都不一样。",
          "「流程」是这个项目下的一张图。下拉框里带标记的是当前激活、命令真正会执行的那一份。"
        ],
        targets: ["#tour-project", "#tour-flow"]
      },
      {
        phase: 0,
        title: "新建一份流程",
        body: [
          "点「＋ 新建」会要一个流程 id，然后得到一张空画布。",
          "新图还没写到服务器，标题栏的保存按钮会变黄。展会类项目新建时默认不激活，以免盖掉正在跑的那份。"
        ],
        target: "#btn-new-flow"
      },
      {
        phase: 0,
        title: "激活后命令才会跑它",
        body: [
          "打开「激活」，对应命令才会执行这张图。有的项目同时只允许一份激活，打开这份会自动关掉其它。",
          "只想改图、还不想上场，可以先不激活，用后面的「演练」验证。"
        ],
        target: "#btn-flow-enabled"
      },
      {
        phase: 1,
        title: "从这里拖功能块",
        body: [
          "左侧是节点面板。上面是当前项目专有动作（导航、抓放等），下面是通用控制（延时、条件、并行）。",
          "拖到中间画布，或单击直接放下。颜色按分类区分，和画布上的块一致。"
        ],
        target: "#palette",
        before: function (done) {
          expandPanelForTour("#palette", "restore-palette");
          afterLayout(done);
        }
      },
      {
        phase: 1,
        title: "点一项就能放下",
        body: [
          "例如先放一个导航或延时。每个块上边是入口，下边是出口；条件块会有 true / false 两个出口。工具栏「↓ 上→下」可切成左→右，入口出口就换到左右两边。",
          "放错了：点中块后按 Delete 删除。起点块标题里会带 ★。",
          "参数差不多的块不用重配：点中后 Ctrl+C 复制、Ctrl+V 粘贴，或 Ctrl+D 原地再生一个。只复制一块时连线仍要自己拉。在空白处拖出矩形可框选多块，两端都在框里的连线会一起复制。"
        ],
        targetFn: firstPaletteItem,
        before: function (done) {
          expandPanelForTour("#palette", "restore-palette");
          afterLayout(done);
        }
      },
      {
        phase: 1,
        title: "在画布上连成一条流程",
        body: [
          "拖块改位置，会吸附到背景的网格点上（按住 Alt 拖可微调）。从出口小圆点按住，拉到下一块的入口小圆点，松开即连线。往回指的线会自动绕到图的外侧，画成虚线。",
          "点连线可选中，再按 Delete 断开。点中一块时只有它的连线高亮，方便顺着看。在空白处按住拖出矩形可框选功能块和连线，再拖其中一块即可整组移动，右侧还能一键对齐、等距。Ctrl（⌘）+ 滚轮缩放，或用工具栏的 − ＋ 适应。"
        ],
        target: "#canvas-wrapper"
      },
      {
        phase: 1,
        title: "在右侧改这个块的参数",
        body: [
          "点画布上的块，右侧会出现参数表（目标点位、延时秒数等）。改完立刻写进内存。",
          "要持久化必须再点保存。相关连线也可以在这里改分支或删掉。"
        ],
        target: "#inspector",
        before: function (done) {
          expandPanelForTour("#inspector", "restore-inspector");
          afterLayout(done);
        }
      },
      {
        phase: 1,
        title: "保存，并先做结构校验",
        body: [
          "「💾 保存」把图写到服务器。黄色表示有未保存修改，绿色表示已同步。",
          "「✔ 校验」只检查起点、连线、必填参数，不驱动机器人。通过后再演练。"
        ],
        targets: ["#btn-save", "#btn-validate"]
      },
      {
        phase: 1,
        title: "输出流程，方便软件更新后迁回",
        body: [
          "「⬇ 输出」把当前图或本项目全部流程下载到本机。换镜像 / 升级软件会盖掉容器里的流程图，更新前请先输出。",
          "更新完成后仍点这个按钮，选「导入」即可还原。单份 JSON 和全部流程迁移包都能认。"
        ],
        target: "#btn-export"
      },
      {
        phase: 2,
        title: "演练：用 mock 空跑一遍",
        body: [
          "「▶ 演练」用 mock 机器人按当前画布走一遍，不会碰生产机器人，也不走「启动 / START_WORKING」。",
          "后端会按需拉起 mock；再点一次按钮即可取消。画布上的块会按执行顺序变色。"
        ],
        target: "#btn-dryrun"
      },
      {
        phase: 2,
        title: "看每一步有没有跑通",
        body: [
          "底部是执行日志和演练轨迹：保存结果、校验错误、每个节点的开始/结束都会打在这里。",
          "演练失败时先看这一栏，再回头改块的参数或连线。"
        ],
        target: "#log-panel"
      },
      {
        phase: 2,
        title: "导航点位在这里改",
        body: [
          "「📍 点位」编辑当前项目 robot_config 里的导航坐标。导航类功能块的下拉选项来自这份列表。",
          "改完点位后记得保存；属性面板里的目标点位下拉会自动刷新。"
        ],
        target: "#btn-poses"
      },
      {
        phase: 3,
        title: "运行控制：交给主程序",
        body: [
          "「🤖 运行控制」作用的是正在跑的 main.py，不是顶部的演练。用来启动系统、模拟下发业务命令。",
          "下一步会打开面板，并标出新手该开的 Mock 开关——结合教程请用 mock 代替真机。"
        ],
        target: "#btn-run-panel"
      },
      {
        phase: 3,
        title: "新手请打开 Mock",
        body: [
          "这个开关按配置文件里的本机机器人（名字和端口）启动 mock_rosbridge，以及机械臂 HTTP mock（http://127.0.0.1:18080/）。端口已被占用时会弹窗提示，不会自动换端口，也不会改配置。",
          "没开 Mock 时，「启动」会去连配置文件里的真实机器人。端口冲突时先把配置里的 port 改成空闲端口，再打开 Mock。"
        ],
        target: ".run-mock-switch",
        needRun: true,
        before: function (done) { ensureRunControlForTour(done); }
      },
      {
        phase: 3,
        title: "启动系统，再发业务命令",
        body: [
          "底部「启动」发 START_WORKING：初始化并进入可接收命令的状态。「重置」清调度记忆并休眠。",
          "开着 Mock 时，启动连的是模拟机器人。没开 Mock 才会去连配置里的真机。"
        ],
        targets: [".run-dock"],
        needRun: true,
        before: function (done) { ensureRunControlForTour(done); }
      },
      {
        phase: 3,
        title: "用面板模拟下发命令",
        body: [
          "「模拟 HTTP 发送」等同 WCS / curl 打到命令端口，用来触发业务流程（如开始作业、取箱）。",
          "发的是真实调度指令。结合教程时请先打开 Mock，这样命令会打到模拟机器人而不是现场设备。"
        ],
        targets: [".send-panel"],
        needRun: true,
        before: function (done) { ensureRunControlForTour(done); }
      },
      {
        phase: 3,
        title: "主程序终端输出",
        body: [
          "「🖥 主程序输出」另开一页，显示 main.py 打到终端的详细日志（导航反馈、动作记录等）。",
          "需要 main.py 已在跑。只开了本编辑器、没起主程序时，页面会提示还没有日志。"
        ],
        target: "#btn-console"
      },
      {
        phase: 3,
        title: "可以上手了",
        body: [
          "建议路径：选项目 → 新建或打开流程 → 拖块并连线 → 保存 / 校验 → ▶ 演练（自动 mock）。",
          "确认图没问题后，打开运行控制，新手打开 Mock，再启动系统、发送命令。随时可再点「使用说明」。"
        ]
      }
    ];
  }

  function firstPaletteItem() {
    return document.querySelector(".palette-item");
  }

  function expandPanelForTour(sel, restoreId) {
    var panel = $(sel);
    if (panel && panel.classList.contains("collapsed")) {
      var btn = document.getElementById(restoreId);
      if (btn) btn.click();
    }
  }

  function ensureRunControlForTour(done) {
    if (document.querySelector(".run-mock-switch")) {
      afterLayout(done);
      return;
    }
    openRunControl();
    var n = 0;
    (function wait() {
      n += 1;
      if (document.querySelector(".run-mock-switch") || n > 50) {
        afterLayout(done);
        return;
      }
      setTimeout(wait, 40);
    })();
  }

  function closeTourRunControl() {
    if (runControlCloser) runControlCloser();
  }

  function dismissEditorModals() {
    if (runControlCloser) runControlCloser();
    $all(".modal-mask").forEach(function (m) {
      if (m.parentNode) m.parentNode.removeChild(m);
    });
  }

  function afterLayout(fn) {
    requestAnimationFrame(function () {
      requestAnimationFrame(fn);
    });
  }

  function markGuideDone() {
    try { window.localStorage.setItem(GUIDE_STORAGE_KEY, "1"); } catch (e) {}
  }

  function maybeAutoStartTour() {
    if (tourAutoTried) return;
    tourAutoTried = true;
    try {
      if (window.localStorage.getItem(GUIDE_STORAGE_KEY) === "1") return;
    } catch (e) {}
    setTimeout(function () {
      if (!tour) startGuide(true);
    }, 700);
  }

  function startGuide(fromAuto) {
    if (tour) stopGuide(false);
    dismissEditorModals();
    var steps = guideSteps();
    var root = document.createElement("div");
    root.id = "tour-root";

    var hit = document.createElement("div");
    hit.className = "tour-hit";
    var spot = document.createElement("div");
    spot.className = "tour-spotlight tour-full";
    var wire = document.createElement("div");
    wire.className = "tour-wire";
    wire.style.display = "none";
    var corners = ["tl", "tr", "bl", "br"].map(function (pos) {
      var c = document.createElement("div");
      c.className = "tour-corner " + pos;
      c.style.display = "none";
      return c;
    });
    var card = document.createElement("div");
    card.className = "tour-card";

    root.appendChild(hit);
    root.appendChild(spot);
    root.appendChild(wire);
    corners.forEach(function (c) { root.appendChild(c); });
    root.appendChild(card);
    document.body.appendChild(root);
    var guideBtn = $("#btn-guide");
    if (guideBtn) guideBtn.classList.add("tour-on");

    tour = { root: root, step: 0, steps: steps, spot: spot, wire: wire, corners: corners, card: card };

    function onKey(e) {
      if (!tour) return;
      if (e.key === "Escape") {
        e.preventDefault(); e.stopPropagation(); stopGuide(true);
      } else if (e.key === "ArrowRight" || e.key === "Enter") {
        e.preventDefault(); e.stopPropagation(); tourNext();
      } else if (e.key === "ArrowLeft") {
        e.preventDefault(); e.stopPropagation(); tourPrev();
      }
    }
    function onReflow() {
      if (tour) layoutTourStep(tour.steps[tour.step], true);
    }
    tour.onKey = onKey;
    tour.onReflow = onReflow;
    document.addEventListener("keydown", onKey, true);
    window.addEventListener("resize", onReflow);
    window.addEventListener("scroll", onReflow, true);

    showTourStep(0);
    if (!fromAuto) markGuideDone();
  }

  function stopGuide(remember) {
    if (!tour) return;
    closeTourRunControl();
    document.removeEventListener("keydown", tour.onKey, true);
    window.removeEventListener("resize", tour.onReflow);
    window.removeEventListener("scroll", tour.onReflow, true);
    if (tour.root && tour.root.parentNode) tour.root.parentNode.removeChild(tour.root);
    var guideBtn = $("#btn-guide");
    if (guideBtn) guideBtn.classList.remove("tour-on");
    tour = null;
    if (remember) markGuideDone();
  }

  function tourPrev() {
    if (!tour || tour.step <= 0) return;
    showTourStep(tour.step - 1);
  }

  function tourNext() {
    if (!tour) return;
    if (tour.step >= tour.steps.length - 1) {
      stopGuide(true);
      return;
    }
    showTourStep(tour.step + 1);
  }

  function showTourStep(idx) {
    if (!tour) return;
    tour.step = idx;
    var step = tour.steps[idx];
    if (!step.needRun) closeTourRunControl();
    renderTourCard(step, idx, tour.steps.length);
    var go = function () { layoutTourStep(step, false); };
    if (step.before) step.before(go);
    else afterLayout(go);
  }

  function renderTourCard(step, idx, total) {
    var card = tour.card;
    card.innerHTML = "";

    var kicker = document.createElement("div");
    kicker.className = "tour-kicker";
    var phases = document.createElement("div");
    phases.className = "tour-phases";
    ["建流程", "拖块", "演练", "实机"].forEach(function (name, i) {
      var s = document.createElement("span");
      s.textContent = name;
      var cur = typeof step.phase === "number" ? step.phase : 0;
      if (i < cur) s.className = "done";
      else if (i === cur) s.className = "now";
      phases.appendChild(s);
    });
    var count = document.createElement("span");
    count.textContent = (idx + 1) + " / " + total;
    kicker.appendChild(phases);
    kicker.appendChild(count);
    card.appendChild(kicker);

    var h = document.createElement("h4");
    h.textContent = step.title;
    card.appendChild(h);

    if (step.welcome) {
      var mini = document.createElement("div");
      mini.className = "tour-steps-mini";
      [
        ["1. 建流程", "选项目、新建或打开、激活"],
        ["2. 拖功能块", "从左侧拖到画布并连线"],
        ["3. 演练", "▶ 演练自动走 mock"],
        ["4. 运行控制", "新手打开 Mock 再启动"]
      ].forEach(function (row) {
        var chip = document.createElement("div");
        chip.className = "tour-chip";
        var b = document.createElement("b");
        b.textContent = row[0];
        chip.appendChild(b);
        chip.appendChild(document.createTextNode(row[1]));
        mini.appendChild(chip);
      });
      card.appendChild(mini);
    }

    var body = document.createElement("div");
    body.className = "tour-body";
    (step.body || []).forEach(function (text) {
      var p = document.createElement("p");
      p.textContent = text;
      body.appendChild(p);
    });
    card.appendChild(body);

    var nav = document.createElement("div");
    nav.className = "tour-nav";
    var skip = document.createElement("button");
    skip.className = "tour-skip";
    skip.textContent = "跳过";
    skip.title = "关闭说明（Esc）";
    skip.addEventListener("click", function () { stopGuide(true); });
    nav.appendChild(skip);

    var prev = document.createElement("button");
    prev.textContent = "上一步";
    prev.disabled = idx === 0;
    prev.addEventListener("click", tourPrev);
    nav.appendChild(prev);

    var next = document.createElement("button");
    next.className = "primary";
    next.textContent = idx >= total - 1 ? "完成" : "下一步";
    next.addEventListener("click", tourNext);
    nav.appendChild(next);
    card.appendChild(nav);
  }

  function collectTourEls(step) {
    var els = [];
    if (step.targetFn) {
      var one = step.targetFn();
      if (one) els.push(one);
    }
    var sels = step.targets || (step.target ? [step.target] : []);
    sels.forEach(function (sel) {
      var el = document.querySelector(sel);
      if (el) els.push(el);
    });
    return els;
  }

  function unionRect(els) {
    var r = null;
    els.forEach(function (el) {
      var b = el.getBoundingClientRect();
      if (!b.width && !b.height) return;
      if (!r) {
        r = { top: b.top, left: b.left, right: b.right, bottom: b.bottom };
      } else {
        r.top = Math.min(r.top, b.top);
        r.left = Math.min(r.left, b.left);
        r.right = Math.max(r.right, b.right);
        r.bottom = Math.max(r.bottom, b.bottom);
      }
    });
    if (!r) return null;
    return { top: r.top, left: r.left, width: r.right - r.left, height: r.bottom - r.top,
             bottom: r.bottom, right: r.right };
  }

  function layoutTourStep(step, fromReflow) {
    if (!tour) return;
    var els = collectTourEls(step);
    if (els.length && !fromReflow) {
      try { els[0].scrollIntoView({ block: "nearest", inline: "nearest" }); } catch (e) {}
    }
    var hole = unionRect(els);
    var pad = 8;
    if (hole) {
      hole.top -= pad; hole.left -= pad;
      hole.width += pad * 2; hole.height += pad * 2;
      hole.bottom = hole.top + hole.height;
      hole.right = hole.left + hole.width;
    }
    applySpotlight(hole);
    placeTourCard(tour.card, hole);
  }

  function applySpotlight(hole) {
    var spot = tour.spot, wire = tour.wire;
    if (!hole) {
      spot.className = "tour-spotlight tour-full";
      spot.style.top = "0px";
      spot.style.left = "0px";
      spot.style.width = "0px";
      spot.style.height = "0px";
      wire.style.display = "none";
      tour.corners.forEach(function (c) { c.style.display = "none"; });
      return;
    }
    spot.className = "tour-spotlight";
    spot.style.top = hole.top + "px";
    spot.style.left = hole.left + "px";
    spot.style.width = Math.max(hole.width, 8) + "px";
    spot.style.height = Math.max(hole.height, 8) + "px";
    wire.style.display = "block";
    wire.style.top = hole.top + "px";
    wire.style.left = hole.left + "px";
    wire.style.width = Math.max(hole.width, 8) + "px";
    wire.style.height = Math.max(hole.height, 8) + "px";
    var inset = 1;
    var size = 13;
    var map = {
      tl: [hole.top - inset, hole.left - inset],
      tr: [hole.top - inset, hole.right - size + inset],
      bl: [hole.bottom - size + inset, hole.left - inset],
      br: [hole.bottom - size + inset, hole.right - size + inset]
    };
    tour.corners.forEach(function (c) {
      var pos = c.className.replace("tour-corner ", "");
      var xy = map[pos];
      if (!xy) return;
      c.style.display = "block";
      c.style.top = xy[0] + "px";
      c.style.left = xy[1] + "px";
    });
  }

  function placeTourCard(card, hole) {
    var vw = window.innerWidth, vh = window.innerHeight;
    var cw = card.offsetWidth || 420;
    var ch = card.offsetHeight || 220;
    var gap = 14, margin = 10;
    var x, y;
    if (!hole) {
      x = Math.max(margin, (vw - cw) / 2);
      y = Math.max(margin, (vh - ch) / 2);
      card.style.left = x + "px";
      card.style.top = y + "px";
      return;
    }
    var space = {
      bottom: vh - hole.bottom - gap,
      top: hole.top - gap,
      right: vw - hole.right - gap,
      left: hole.left - gap
    };
    var side = "bottom";
    if (space.bottom >= ch + margin) side = "bottom";
    else if (space.top >= ch + margin) side = "top";
    else if (space.right >= cw + margin) side = "right";
    else if (space.left >= cw + margin) side = "left";
    else {
      var best = "bottom", bestVal = space.bottom;
      ["top", "right", "left"].forEach(function (k) {
        if (space[k] > bestVal) { bestVal = space[k]; best = k; }
      });
      side = best;
    }
    if (side === "bottom") {
      x = hole.left;
      y = hole.bottom + gap;
    } else if (side === "top") {
      x = hole.left;
      y = hole.top - ch - gap;
    } else if (side === "right") {
      x = hole.right + gap;
      y = hole.top;
    } else {
      x = hole.left - cw - gap;
      y = hole.top;
    }
    x = Math.max(margin, Math.min(x, vw - cw - margin));
    y = Math.max(margin, Math.min(y, vh - ch - margin));
    card.style.left = x + "px";
    card.style.top = y + "px";
  }

  // 直接关标签页/刷新时浏览器自带的"离开此网站？"确认（自定义文案已被现代浏览器忽略，
  // 只要 preventDefault 就会弹出浏览器标准提示）
  window.addEventListener("beforeunload", function (e) {
    if (!state.dirty) return;
    e.preventDefault();
    e.returnValue = "";
  });

  document.addEventListener("DOMContentLoaded", init);
})();

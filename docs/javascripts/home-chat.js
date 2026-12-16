/**
 * 首页群聊示例的逐条出场动画。
 *
 * 首页（docs/README.md）里每张 .yl-chat 卡片滚动进视口时，卡片内的 .yl-msg 按顺序
 * 一条条出现：群友的消息间隔短，她的回复间隔长一些，像在打字。动画本身由
 * stylesheets/extra.css 的 .yl-anim / .is-playing 两组规则负责，这里只负责
 * 计算每条消息的延迟、在合适的时机加上 is-playing。
 *
 * 由 zensical.toml 的 extra_javascript 引入，每个页面都会加载；页面上没有 .yl-chat 时直接返回。
 */

(function () {
  // 根据上一条消息的长度留出阅读时间，月璃接话前再稍停一下。单位为秒。
  var MIN_GAP = 1.0;
  var MAX_GAP = 2.2;
  var REPLY_PAUSE = 0.25;

  /**
   * 给页面上的群聊卡片挂上出场动画。
   *
   * 系统开启「减少动态效果」或浏览器不支持 IntersectionObserver 时不加动画，
   * 消息保持原样直接显示；只有加了 yl-anim 的卡片才会被样式表隐藏，
   * 所以脚本失效时内容不会消失。
   */
  var observer;
  function setup() {
    // 即时导航会替换正文，解绑上一页尚未进入视口的卡片。
    if (observer) observer.disconnect();
    var chats = document.querySelectorAll(".yl-chat");
    if (!chats.length) return;
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    if (!("IntersectionObserver" in window)) return;

    observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        entry.target.classList.add("is-playing");
        observer.unobserve(entry.target);
      });
    }, { threshold: 0.1 });

    chats.forEach(function (chat) {
      var delay = 0;
      var messages = chat.querySelectorAll(".yl-msg");
      messages.forEach(function (msg, index) {
        if (index === 0) return;
        var previous = messages[index - 1];
        var length = previous.querySelector(".yl-msg__text").textContent.trim().length;
        delay += Math.min(MAX_GAP, Math.max(MIN_GAP, length * 0.09));
        if (msg.classList.contains("yl-msg--her") && !previous.classList.contains("yl-msg--her")) {
          delay += REPLY_PAUSE;
        }
        msg.style.setProperty("--yl-delay", delay.toFixed(2) + "s");
      });
      chat.classList.add("yl-anim");
      observer.observe(chat);
    });
  }

  // 站点开了即时导航，换页不会重新执行脚本；主题提供的 document$ 在每次换页后发出一次。
  if (window.document$ && typeof window.document$.subscribe === "function") {
    window.document$.subscribe(setup);
  } else {
    document.addEventListener("DOMContentLoaded", setup);
  }
})();

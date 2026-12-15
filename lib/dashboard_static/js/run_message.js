  var RM_HTTPS = /^https:\/\/[^\s<>]+$/i;
  var RM_MAX_DEPTH = 4;

  function rmFlush(parent, buf) {
    if (buf) parent.appendChild(document.createTextNode(buf));
    return '';
  }

  function rmCodeSpan(s, i) {
    var openEnd = i;
    while (s.charAt(openEnd) === '`') openEnd += 1;
    var ticks = openEnd - i;
    for (var j = openEnd; j < s.length; ) {
      if (s.charAt(j) !== '`') { j += 1; continue; }
      var closeEnd = j;
      while (s.charAt(closeEnd) === '`') closeEnd += 1;
      if (closeEnd - j === ticks) return {start: openEnd, end: j, next: closeEnd};
      j = closeEnd;
    }
    return {start: -1, end: -1, next: openEnd};
  }

  function rmCodeText(raw) {
    if (raw.length >= 2 && raw.charAt(0) === ' ' && raw.charAt(raw.length - 1) === ' ' && /[^ ]/.test(raw)) {
      return raw.slice(1, -1);
    }
    return raw;
  }

  function rmBracketClose(s, start) {
    var depth = 1;
    for (var j = start; j < s.length; j++) {
      var c = s.charAt(j);
      if (c === '\n') return -1;
      if (c === '`') {
        var span = rmCodeSpan(s, j);
        if (span.start >= 0 && s.slice(j, span.next).indexOf('\n') !== -1) return -1;
        j = span.next - 1;
        continue;
      }
      if (c === '[') depth += 1;
      else if (c === ']' && --depth === 0) return j;
    }
    return -1;
  }

  function rmParenClose(s, start) {
    var depth = 1;
    for (var j = start; j < s.length; j++) {
      var c = s.charAt(j);
      if (c === '\n') return -1;
      if (c === '(') depth += 1;
      else if (c === ')' && --depth === 0) return j;
    }
    return -1;
  }

  function rmFindBold(s, start) {
    if (start >= s.length || /\s/.test(s.charAt(start))) return -1;
    for (var j = start; j < s.length - 1; j++) {
      var c = s.charAt(j);
      if (c === '`') {
        j = rmCodeSpan(s, j).next - 1;
        continue;
      }
      if (c === '*' && s.charAt(j + 1) === '*') {
        if (j === start) return -1;
        if (/\s/.test(s.charAt(j - 1))) {
          while (s.charAt(j + 1) === '*') j += 1;
          continue;
        }
        while (s.charAt(j + 2) === '*') j += 1;
        if (!/^\*+$/.test(s.slice(start, j))) return j;
      }
    }
    return -1;
  }

  function rmFindItalic(s, start) {
    if (start >= s.length || s.charAt(start) === '*' || /\s/.test(s.charAt(start))) return -1;
    for (var j = start; j < s.length; j++) {
      var c = s.charAt(j);
      if (c === '`') {
        j = rmCodeSpan(s, j).next - 1;
        continue;
      }
      if (c === '*') {
        if (s.charAt(j + 1) === '*') { j += 1; continue; }
        if (j > start && !/\s/.test(s.charAt(j - 1))) return j;
      }
    }
    return -1;
  }

  function rmInline(parent, s, depth, inLink) {
    var buf = '', i = 0;
    while (i < s.length) {
      var c = s.charAt(i);
      if (c === '`') {
        var codeSpan = rmCodeSpan(s, i);
        if (codeSpan.start >= 0) {
          buf = rmFlush(parent, buf);
          var code = document.createElement('code');
          code.className = 'rm-code';
          code.textContent = rmCodeText(s.slice(codeSpan.start, codeSpan.end));
          parent.appendChild(code);
          i = codeSpan.next;
          continue;
        }
        buf += s.slice(i, codeSpan.next);
        i = codeSpan.next;
        continue;
      } else if (c === '!' && s.charAt(i + 1) === '[') {
        var imgEnd = rmBracketClose(s, i + 2);
        if (imgEnd >= i + 2 && s.charAt(imgEnd + 1) === '(') {
          var imgUrlEnd = rmParenClose(s, imgEnd + 2);
          if (imgUrlEnd > imgEnd + 2) {
            buf += s.slice(i + 2, imgEnd);
            i = imgUrlEnd + 1;
            continue;
          }
        }
      } else if (c === '[' && !inLink) {
        var lblEnd = rmBracketClose(s, i + 1);
        if (lblEnd > i + 1 && s.charAt(lblEnd + 1) === '(') {
          var urlEnd = rmParenClose(s, lblEnd + 2);
          if (urlEnd > lblEnd + 2) {
            var href = s.slice(lblEnd + 2, urlEnd);
            if (RM_HTTPS.test(href)) {
              buf = rmFlush(parent, buf);
              var a = document.createElement('a');
              a.className = 'rm-link';
              a.setAttribute('href', href);
              a.setAttribute('target', '_blank');
              a.setAttribute('rel', 'noopener noreferrer');
              if (depth < RM_MAX_DEPTH) rmInline(a, s.slice(i + 1, lblEnd), depth + 1, true);
              else a.textContent = s.slice(i + 1, lblEnd);
              parent.appendChild(a);
              i = urlEnd + 1;
              continue;
            }
          }
        }
      } else if (c === '*' && depth < RM_MAX_DEPTH) {
        if (s.charAt(i + 1) === '*') {
          var endBold = rmFindBold(s, i + 2);
          if (endBold > i + 2) {
            buf = rmFlush(parent, buf);
            var strong = document.createElement('strong');
            rmInline(strong, s.slice(i + 2, endBold), depth + 1, inLink);
            parent.appendChild(strong);
            i = endBold + 2;
            continue;
          }
          while (s.charAt(i) === '*') { buf += '*'; i += 1; }
          continue;
        }
        var endItalic = rmFindItalic(s, i + 1);
        if (endItalic > i + 1) {
          buf = rmFlush(parent, buf);
          var em = document.createElement('em');
          rmInline(em, s.slice(i + 1, endItalic), depth + 1, inLink);
          parent.appendChild(em);
          i = endItalic + 1;
          continue;
        }
      }
      buf += c;
      i += 1;
    }
    rmFlush(parent, buf);
  }

  function rvMessage(node, record) {
    if (typeof node.replaceChildren === 'function') node.replaceChildren();
    var text = record && typeof record.text === 'string' ? record.text.replace(/\r\n?/g, '\n') : '';
    var parts = text ? text.split(/\n[ \t]*\n+/) : [];
    for (var i = 0; i < parts.length; i++) {
      var chunk = parts[i].replace(/^\n+|\n+$/g, '');
      if (!chunk) continue;
      var p = document.createElement('p');
      p.className = 'rm-p';
      rmInline(p, chunk, 0, false);
      node.appendChild(p);
    }
    if (record && record.cut === true) {
      var cut = document.createElement('p');
      cut.className = 'rm-cut';
      cut.textContent = 'message cut';
      node.appendChild(cut);
    }
  }

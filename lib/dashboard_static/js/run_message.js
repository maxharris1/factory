  var RM_HTTPS = /^https:\/\/[^\s<>]+$/i;
  var RM_MAX_DEPTH = 4;
  var RM_BLANK = /^[ \t]*$/;
  var RM_HEADING = /^ {0,3}(#{1,3})[ \t]+(\S.*?)[ \t]*$/;
  var RM_HR = /^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$/;
  var RM_FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})(.*)$/;
  var RM_QUOTE = /^ {0,3}>(?: ?(.*))$/;
  var RM_LIST = /^([ \t]*)(?:([-*])|(\d+)\.)[ \t]+(\S.*)$/;
  var RM_PIPE_LINE = /^ {0,3}\|/;
  var RM_TABLE_SEP = /^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)+\|?[ \t]*$/;
  var RM_TABLE_SEP_ONE = /^ {0,3}\|[ \t]*:?-+:?[ \t]*\|[ \t]*$/;
  var RM_MAX_QUOTE_DEPTH = 2;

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

  function rmPlainP(parent, text) {
    var p = document.createElement('p');
    p.className = 'rm-p';
    p.textContent = text;
    parent.appendChild(p);
  }

  function rmIndent(s) {
    var w = 0;
    for (var i = 0; i < s.length; i++) w += s.charAt(i) === '\t' ? 4 : 1;
    return w;
  }

  function rmFenceOpen(line) {
    var m = RM_FENCE_OPEN.exec(line);
    if (!m) return null;
    var ch = m[1].charAt(0);
    if (ch === '`' && m[2].indexOf('`') !== -1) return null;
    return {ch: ch, len: m[1].length};
  }

  function rmFenceClose(line, ch, len) {
    var i = 0;
    while (i < line.length && i < 3 && line.charAt(i) === ' ') i += 1;
    var run = 0;
    while (i < line.length && line.charAt(i) === ch) { run += 1; i += 1; }
    if (run < len) return false;
    while (i < line.length) {
      var c = line.charAt(i);
      if (c !== ' ' && c !== '\t') return false;
      i += 1;
    }
    return true;
  }

  function rmParseList(line) {
    if (RM_HR.test(line)) return null;
    var m = RM_LIST.exec(line);
    if (!m) return null;
    return {indent: rmIndent(m[1]), ordered: !!m[3], start: m[3] ? parseInt(m[3], 10) : 1, text: m[4]};
  }

  function rmIsTableSep(line) {
    return RM_TABLE_SEP.test(line) || RM_TABLE_SEP_ONE.test(line);
  }

  function rmTableKind(lines, i) {
    if (i + 1 >= lines.length) return 0;
    if (!RM_BLANK.test(lines[i]) && lines[i].indexOf('|') !== -1 && rmIsTableSep(lines[i + 1])) return 1;
    if (RM_PIPE_LINE.test(lines[i]) && RM_PIPE_LINE.test(lines[i + 1])) return 2;
    return 0;
  }

  function rmStartsBlock(lines, i, quoteDepth) {
    var line = lines[i];
    if (rmFenceOpen(line) || RM_HEADING.test(line) || RM_HR.test(line)) return true;
    if (quoteDepth < RM_MAX_QUOTE_DEPTH && RM_QUOTE.test(line)) return true;
    if (rmTableKind(lines, i)) return true;
    var item = rmParseList(line);
    return !!(item && item.indent <= 3);
  }

  function rmListEl(ordered, start) {
    var el = document.createElement(ordered ? 'ol' : 'ul');
    el.className = 'rm-list';
    if (ordered && start !== 1) el.setAttribute('start', String(start));
    return el;
  }

  function rmBlocks(parent, text, quoteDepth) {
    var lines = text ? text.split('\n') : [];
    var i = 0;
    while (i < lines.length) {
      var line = lines[i];
      if (RM_BLANK.test(line)) { i += 1; continue; }

      var fence = rmFenceOpen(line);
      if (fence) {
        var closeAt = -1;
        for (var j = i + 1; j < lines.length; j++) {
          if (rmFenceClose(lines[j], fence.ch, fence.len)) { closeAt = j; break; }
        }
        if (closeAt < 0) {
          rmPlainP(parent, lines.slice(i).join('\n').replace(/\n+$/, ''));
          break;
        }
        var pre = document.createElement('pre');
        pre.className = 'rm-pre';
        var code = document.createElement('code');
        code.textContent = lines.slice(i + 1, closeAt).join('\n');
        pre.appendChild(code);
        parent.appendChild(pre);
        i = closeAt + 1;
        continue;
      }

      var hm = RM_HEADING.exec(line);
      if (hm) {
        var lvl = hm[1].length;
        var h = document.createElement(lvl === 1 ? 'h3' : lvl === 2 ? 'h4' : 'h5');
        h.className = 'rm-h rm-h' + lvl;
        rmInline(h, hm[2].replace(/[ \t]+#+$/, ''), 0, false);
        parent.appendChild(h);
        i += 1;
        continue;
      }

      if (RM_HR.test(line)) {
        var hr = document.createElement('hr');
        hr.className = 'rm-hr';
        parent.appendChild(hr);
        i += 1;
        continue;
      }

      if (quoteDepth < RM_MAX_QUOTE_DEPTH && RM_QUOTE.test(line)) {
        var qLines = [];
        var qStart = i;
        while (i < lines.length) {
          var qm = RM_QUOTE.exec(lines[i]);
          if (!qm) break;
          qLines.push(qm[1]);
          i += 1;
        }
        var bq = document.createElement('blockquote');
        bq.className = 'rm-quote';
        rmBlocks(bq, qLines.join('\n'), quoteDepth + 1);
        if (bq.children.length) parent.appendChild(bq);
        else rmPlainP(parent, lines.slice(qStart, i).join('\n'));
        continue;
      }

      var tableKind = rmTableKind(lines, i);
      if (tableKind) {
        var tStart = i;
        i += 2;
        while (i < lines.length && !RM_BLANK.test(lines[i])) {
          if (tableKind === 2) {
            if (!RM_PIPE_LINE.test(lines[i])) break;
          } else if (lines[i].indexOf('|') === -1 || rmFenceOpen(lines[i]) || RM_HEADING.test(lines[i]) || RM_HR.test(lines[i]) || RM_QUOTE.test(lines[i])) {
            break;
          }
          i += 1;
        }
        var src = document.createElement('pre');
        src.className = 'rm-src';
        src.textContent = lines.slice(tStart, i).join('\n');
        parent.appendChild(src);
        continue;
      }

      var firstItem = rmParseList(line);
      if (firstItem && firstItem.indent <= 3) {
        var lStart = i;
        var items = [];
        var nestedIndent = -1;
        var malformed = false;
        while (i < lines.length && !RM_BLANK.test(lines[i])) {
          var it = rmParseList(lines[i]);
          if (!it) break;
          if (it.indent <= firstItem.indent + 1) {
            if (it.ordered !== firstItem.ordered) break;
            nestedIndent = -1;
            items.push({depth: 0, item: it});
          } else {
            if (nestedIndent === -1) nestedIndent = it.indent;
            else if (it.indent > nestedIndent + 1) malformed = true;
            items.push({depth: 1, item: it});
          }
          i += 1;
        }
        if (malformed) {
          rmPlainP(parent, lines.slice(lStart, i).join('\n'));
        } else {
          var list = rmListEl(firstItem.ordered, firstItem.start);
          var topLi = null;
          var subList = null;
          var subOrdered = false;
          for (var k = 0; k < items.length; k++) {
            var entry = items[k];
            var li = document.createElement('li');
            rmInline(li, entry.item.text, 0, false);
            if (entry.depth === 0) {
              list.appendChild(li);
              topLi = li;
              subList = null;
            } else {
              if (!subList || subOrdered !== entry.item.ordered) {
                subList = rmListEl(entry.item.ordered, entry.item.start);
                subOrdered = entry.item.ordered;
                topLi.appendChild(subList);
              }
              subList.appendChild(li);
            }
          }
          parent.appendChild(list);
        }
        continue;
      }

      var pLines = [line];
      i += 1;
      while (i < lines.length && !RM_BLANK.test(lines[i]) && !rmStartsBlock(lines, i, quoteDepth)) {
        pLines.push(lines[i]);
        i += 1;
      }
      var p = document.createElement('p');
      p.className = 'rm-p';
      rmInline(p, pLines.join('\n'), 0, false);
      parent.appendChild(p);
    }
  }

  function rvMessage(node, record) {
    if (typeof node.replaceChildren === 'function') node.replaceChildren();
    var text = record && typeof record.text === 'string' ? record.text.replace(/\r\n?/g, '\n') : '';
    try {
      rmBlocks(node, text, 0);
    } catch (_err) {
      if (typeof node.replaceChildren === 'function') node.replaceChildren();
      if (text) rmPlainP(node, text);
    }
    if (record && record.cut === true) {
      var cut = document.createElement('p');
      cut.className = 'rm-cut';
      cut.textContent = 'message cut';
      node.appendChild(cut);
    }
  }

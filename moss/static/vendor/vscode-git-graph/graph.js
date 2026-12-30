const GitGraphRenderer = (() => {
  class Branch {
      constructor(colour) {
          this.lines = [];
          this.end = 0;
          this.numUncommitted = 0;
          this.colour = colour;
      }
      addLine(p1, p2, isCommitted, lockedFirst) {
          this.lines.push({ p1: p1, p2: p2, lockedFirst: lockedFirst });
          if (isCommitted) {
              if (p2.y < this.numUncommitted)
                  this.numUncommitted = p2.y;
          }
          else {
              this.numUncommitted++;
          }
      }
      getColour() {
          return this.colour;
      }
      getEnd() {
          return this.end;
      }
      setEnd(end) {
          this.end = end;
      }
      draw(svg, config, expandAt) {
          let colour = config.graphColours[this.colour % config.graphColours.length], i, x1, y1, x2, y2, lines = [], curPath = '', curColour = '', d = config.grid.y * (config.graphStyle === 'angular' ? 0.38 : 0.8);
          for (i = 0; i < this.lines.length; i++) {
              x1 = this.lines[i].p1.x * config.grid.x + config.grid.offsetX;
              y1 = this.lines[i].p1.y * config.grid.y + config.grid.offsetY;
              x2 = this.lines[i].p2.x * config.grid.x + config.grid.offsetX;
              y2 = this.lines[i].p2.y * config.grid.y + config.grid.offsetY;
              if (expandAt > -1) {
                  if (this.lines[i].p1.y > expandAt) {
                      y1 += config.grid.expandY;
                      y2 += config.grid.expandY;
                  }
                  else if (this.lines[i].p2.y > expandAt) {
                      if (x1 === x2) {
                          y2 += config.grid.expandY;
                      }
                      else if (this.lines[i].lockedFirst) {
                          lines.push({ p1: { x: x1, y: y1 }, p2: { x: x2, y: y2 }, isCommitted: i >= this.numUncommitted, lockedFirst: this.lines[i].lockedFirst });
                          lines.push({ p1: { x: x2, y: y1 + config.grid.y }, p2: { x: x2, y: y2 + config.grid.expandY }, isCommitted: i >= this.numUncommitted, lockedFirst: this.lines[i].lockedFirst });
                          continue;
                      }
                      else {
                          lines.push({ p1: { x: x1, y: y1 }, p2: { x: x1, y: y2 - config.grid.y + config.grid.expandY }, isCommitted: i >= this.numUncommitted, lockedFirst: this.lines[i].lockedFirst });
                          y1 += config.grid.expandY;
                          y2 += config.grid.expandY;
                      }
                  }
              }
              lines.push({ p1: { x: x1, y: y1 }, p2: { x: x2, y: y2 }, isCommitted: i >= this.numUncommitted, lockedFirst: this.lines[i].lockedFirst });
          }
          i = 0;
          while (i < lines.length - 1) {
              if (lines[i].p1.x === lines[i].p2.x && lines[i].p2.x === lines[i + 1].p1.x && lines[i + 1].p1.x === lines[i + 1].p2.x && lines[i].p2.y === lines[i + 1].p1.y && lines[i].isCommitted === lines[i + 1].isCommitted) {
                  lines[i].p2.y = lines[i + 1].p2.y;
                  lines.splice(i + 1, 1);
              }
              else {
                  i++;
              }
          }
          for (i = 0; i < lines.length; i++) {
              x1 = lines[i].p1.x;
              y1 = lines[i].p1.y;
              x2 = lines[i].p2.x;
              y2 = lines[i].p2.y;
              if (curPath !== '' && i > 0 && lines[i].isCommitted !== lines[i - 1].isCommitted) {
                  this.drawPath(svg, curPath, curColour);
                  curPath = '';
                  curColour = '';
              }
              if (curPath === '' || (i > 0 && (x1 !== lines[i - 1].p2.x || y1 !== lines[i - 1].p2.y)))
                  curPath += 'M' + x1.toFixed(0) + ',' + y1.toFixed(1);
              if (curColour === '')
                  curColour = lines[i].isCommitted ? colour : '#808080';
              if (x1 === x2) {
                  curPath += 'L' + x2.toFixed(0) + ',' + y2.toFixed(1);
              }
              else {
                  if (config.graphStyle === 'angular') {
                      curPath += 'L' + (lines[i].lockedFirst ? (x2.toFixed(0) + ',' + (y2 - d).toFixed(1)) : (x1.toFixed(0) + ',' + (y1 + d).toFixed(1))) + 'L' + x2.toFixed(0) + ',' + y2.toFixed(1);
                  }
                  else {
                      curPath += 'C' + x1.toFixed(0) + ',' + (y1 + d).toFixed(1) + ' ' + x2.toFixed(0) + ',' + (y2 - d).toFixed(1) + ' ' + x2.toFixed(0) + ',' + y2.toFixed(1);
                  }
              }
          }
          this.drawPath(svg, curPath, curColour);
      }
      drawPath(svg, path, colour) {
          let line1 = document.createElementNS('http://www.w3.org/2000/svg', 'path'), line2 = document.createElementNS('http://www.w3.org/2000/svg', 'path');
          line1.setAttribute('class', 'shaddow');
          line1.setAttribute('d', path);
          line2.setAttribute('class', 'line');
          line2.setAttribute('d', path);
          line2.setAttribute('stroke', colour);
          svg.appendChild(line1);
          svg.appendChild(line2);
      }
  }
  class Vertex {
      constructor(y) {
          this.x = 0;
          this.parents = [];
          this.nextParent = 0;
          this.onBranch = null;
          this.isCommitted = true;
          this.isCurrent = false;
          this.nextX = 0;
          this.connections = [];
          this.y = y;
      }
      addParent(vertex) {
          this.parents.push(vertex);
      }
      hasParents() {
          return this.parents.length > 0;
      }
      getNextParent() {
          if (this.nextParent < this.parents.length)
              return this.parents[this.nextParent];
          return null;
      }
      getLastParent() {
          if (this.nextParent < 1)
              return null;
          return this.parents[this.nextParent - 1];
      }
      registerParentProcessed() {
          this.nextParent++;
      }
      isMerge() {
          return this.parents.length > 1;
      }
      addToBranch(branch, x) {
          if (this.onBranch === null) {
              this.onBranch = branch;
              this.x = x;
          }
      }
      isNotOnBranch() {
          return this.onBranch === null;
      }
      isOnThisBranch(branch) {
          return this.onBranch === branch;
      }
      getBranch() {
          return this.onBranch;
      }
      getPoint() {
          return { x: this.x, y: this.y };
      }
      getNextPoint() {
          return { x: this.nextX, y: this.y };
      }
      getIsCommitted() {
          return this.isCommitted;
      }
      getPointConnectingTo(vertex, onBranch) {
          for (let i = 0; i < this.connections.length; i++) {
              if (this.connections[i].connectsTo === vertex && this.connections[i].onBranch === onBranch)
                  return { x: i, y: this.y };
          }
          return null;
      }
      registerUnavailablePoint(x, connectsToVertex, onBranch) {
          if (x === this.nextX) {
              this.nextX = x + 1;
              this.connections[x] = { connectsTo: connectsToVertex, onBranch: onBranch };
          }
      }
      getColour() {
          return this.onBranch !== null ? this.onBranch.getColour() : 0;
      }
      setNotCommited() {
          this.isCommitted = false;
      }
      setCurrent() {
          this.isCurrent = true;
      }
      draw(svg, config, expandOffset) {
          if (this.onBranch === null)
              return;
          let circle = document.createElementNS('http://www.w3.org/2000/svg', 'circle');
          let colour = this.isCommitted ? config.graphColours[this.onBranch.getColour() % config.graphColours.length] : '#808080';
          circle.setAttribute('cx', (this.x * config.grid.x + config.grid.offsetX).toString());
          circle.setAttribute('cy', (this.y * config.grid.y + config.grid.offsetY + (expandOffset ? config.grid.expandY : 0)).toString());
          circle.setAttribute('r', '4');
          if (this.isCurrent) {
              circle.setAttribute('class', 'current');
              circle.setAttribute('stroke', colour);
          }
          else {
              circle.setAttribute('fill', colour);
          }
          svg.appendChild(circle);
      }
  }
  class Graph {
      constructor(id, config) {
          this.svgGroup = null;
          this.maxWidth = -1;
          this.vertices = [];
          this.branches = [];
          this.availableColours = [];
          this.config = config;
          let svgNamespace = 'http://www.w3.org/2000/svg';
          let defs = document.createElementNS(svgNamespace, 'defs'), linearGradient = document.createElementNS(svgNamespace, 'linearGradient'), mask = document.createElementNS(svgNamespace, 'mask');
          this.svg = document.createElementNS(svgNamespace, 'svg');
          this.svgMaskRect = document.createElementNS(svgNamespace, 'rect');
          this.svgGradientStop1 = document.createElementNS(svgNamespace, 'stop');
          this.svgGradientStop2 = document.createElementNS(svgNamespace, 'stop');
          linearGradient.setAttribute('id', 'GraphGradient');
          this.svgGradientStop1.setAttribute('stop-color', 'white');
          linearGradient.appendChild(this.svgGradientStop1);
          this.svgGradientStop2.setAttribute('stop-color', 'black');
          linearGradient.appendChild(this.svgGradientStop2);
          defs.appendChild(linearGradient);
          mask.setAttribute('id', 'GraphMask');
          this.svgMaskRect.setAttribute('fill', 'url(#GraphGradient)');
          mask.appendChild(this.svgMaskRect);
          defs.appendChild(mask);
          this.svg.appendChild(defs);
          this.setDimensions(0, 0);
          document.getElementById(id).appendChild(this.svg);
      }
      loadCommits(commits, commitHead, commitLookup) {
          this.vertices = [];
          this.branches = [];
          this.availableColours = [];
          let i, j;
          for (i = 0; i < commits.length; i++) {
              this.vertices.push(new Vertex(i));
          }
          for (i = 0; i < commits.length; i++) {
              for (j = 0; j < commits[i].parentHashes.length; j++) {
                  if (typeof commitLookup[commits[i].parentHashes[j]] === 'number') {
                      this.vertices[i].addParent(this.vertices[commitLookup[commits[i].parentHashes[j]]]);
                  }
              }
          }
          if (commits.length > 0) {
              if (commits[0].hash === '*') {
                  this.vertices[0].setCurrent();
                  this.vertices[0].setNotCommited();
              }
              else if (commitHead !== null && typeof commitLookup[commitHead] === 'number') {
                  this.vertices[commitLookup[commitHead]].setCurrent();
              }
          }
          while ((i = this.findStart()) !== -1) {
              this.determinePath(i);
          }
      }
      render(expandedCommit) {
          let group = document.createElementNS('http://www.w3.org/2000/svg', 'g'), i, width = this.getWidth();
          group.setAttribute('mask', 'url(#GraphMask)');
          for (i = 0; i < this.branches.length; i++) {
              this.branches[i].draw(group, this.config, expandedCommit !== null ? expandedCommit.id : -1);
          }
          for (i = 0; i < this.vertices.length; i++) {
              this.vertices[i].draw(group, this.config, expandedCommit !== null && i > expandedCommit.id);
          }
          if (this.svgGroup !== null)
              this.svg.removeChild(this.svgGroup);
          this.svg.appendChild(group);
          this.svgGroup = group;
          this.setDimensions(width, this.getHeight(expandedCommit));
          this.applyMaxWidth(width);
      }
      clear() {
          if (this.svgGroup !== null) {
              this.svg.removeChild(this.svgGroup);
              this.svgGroup = null;
              this.setDimensions(0, 0);
          }
      }
      getWidth() {
          let x = 0, i, p;
          for (i = 0; i < this.vertices.length; i++) {
              p = this.vertices[i].getNextPoint();
              if (p.x > x)
                  x = p.x;
          }
          return x * this.config.grid.x;
      }
      getHeight(expandedCommit) {
          return this.vertices.length * this.config.grid.y + this.config.grid.offsetY - this.config.grid.y / 2 + (expandedCommit !== null ? this.config.grid.expandY : 0);
      }
      getVertexColour(v) {
          return this.vertices[v].getColour() % this.config.graphColours.length;
      }
      limitMaxWidth(maxWidth) {
          this.maxWidth = maxWidth;
          this.applyMaxWidth(this.getWidth());
      }
      setDimensions(width, height) {
          this.svg.setAttribute('width', width.toString());
          this.svg.setAttribute('height', height.toString());
          this.svgMaskRect.setAttribute('width', width.toString());
          this.svgMaskRect.setAttribute('height', height.toString());
      }
      applyMaxWidth(width) {
          let offset1 = this.maxWidth > -1 ? (this.maxWidth - 12) / width : 1;
          let offset2 = this.maxWidth > -1 ? this.maxWidth / width : 1;
          this.svgGradientStop1.setAttribute('offset', offset1.toString());
          this.svgGradientStop2.setAttribute('offset', offset2.toString());
      }
      determinePath(startAt) {
          let i = startAt;
          let vertex = this.vertices[i], parentVertex = this.vertices[i].getNextParent();
          let lastPoint = vertex.isNotOnBranch() ? vertex.getNextPoint() : vertex.getPoint(), curPoint;
          if (parentVertex !== null && vertex.isMerge() && !vertex.isNotOnBranch() && !parentVertex.isNotOnBranch()) {
              let foundPointToParent = false, parentBranch = parentVertex.getBranch();
              for (i = startAt + 1; i < this.vertices.length; i++) {
                  curPoint = this.vertices[i].getPointConnectingTo(parentVertex, parentBranch);
                  if (curPoint !== null) {
                      foundPointToParent = true;
                  }
                  else {
                      curPoint = this.vertices[i].getNextPoint();
                  }
                  parentBranch.addLine(lastPoint, curPoint, vertex.getIsCommitted(), !foundPointToParent && this.vertices[i] !== parentVertex ? lastPoint.x < curPoint.x : true);
                  this.vertices[i].registerUnavailablePoint(curPoint.x, parentVertex, parentBranch);
                  lastPoint = curPoint;
                  if (foundPointToParent) {
                      vertex.registerParentProcessed();
                      break;
                  }
              }
          }
          else {
              let branch = new Branch(this.getAvailableColour(startAt));
              vertex.addToBranch(branch, lastPoint.x);
              vertex.registerUnavailablePoint(lastPoint.x, vertex, branch);
              for (i = startAt + 1; i < this.vertices.length; i++) {
                  curPoint = parentVertex === this.vertices[i] && !parentVertex.isNotOnBranch() ? this.vertices[i].getPoint() : this.vertices[i].getNextPoint();
                  branch.addLine(lastPoint, curPoint, vertex.getIsCommitted(), lastPoint.x < curPoint.x);
                  this.vertices[i].registerUnavailablePoint(curPoint.x, parentVertex, branch);
                  lastPoint = curPoint;
                  if (parentVertex === this.vertices[i]) {
                      vertex.registerParentProcessed();
                      let parentVertexOnBranch = !parentVertex.isNotOnBranch();
                      parentVertex.addToBranch(branch, curPoint.x);
                      vertex = parentVertex;
                      parentVertex = vertex.getNextParent();
                      if (parentVertexOnBranch)
                          break;
                  }
              }
              branch.setEnd(i);
              this.branches.push(branch);
              this.availableColours[branch.getColour()] = i;
          }
      }
      findStart() {
          for (let i = 0; i < this.vertices.length; i++) {
              if (this.vertices[i].getNextParent() !== null || this.vertices[i].isNotOnBranch())
                  return i;
          }
          return -1;
      }
      getAvailableColour(startAt) {
          for (let i = 0; i < this.availableColours.length; i++) {
              if (startAt > this.availableColours[i]) {
                  return i;
              }
          }
          this.availableColours.push(0);
          return this.availableColours.length - 1;
      }
  }
  return Graph;
})();

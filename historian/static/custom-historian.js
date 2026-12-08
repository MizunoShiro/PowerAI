(function() {
  "use strict";

  var files = {bugreport: null, bugreport2: null};
  var enhanced = false;
  var timelineSignals = [];
  var uploadStatusTimer = null;
  var signalAnalysisPromise = null;
  var UPLOAD_TIMEOUT_MS = 30 * 60 * 1000;
  var EXTENDED_ANALYSIS_TIMEOUT_MS = 10 * 60 * 1000;

  if (window.jQuery && $.ajaxSetup) {
    $.ajaxSetup({timeout: UPLOAD_TIMEOUT_MS});
  }

  var TIMELINE_METRICS = {
    brightnessNits: "Brightness (nits)",
    brightnessPercent: "Brightness (%)",
    volumePrefix: "Volume "
  };

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function numberText(value, digits) {
    var number = Number(value);
    return isFinite(number) ? number.toFixed(digits) : "N/A";
  }

  function readUint16(view, offset) {
    return view.getUint16(offset, true);
  }

  function readUint32(view, offset) {
    return view.getUint32(offset, true);
  }

  function findEndOfCentralDirectory(bytes) {
    var view = new DataView(bytes);
    var start = Math.max(0, bytes.byteLength - 65557);
    for (var offset = bytes.byteLength - 22; offset >= start; offset--) {
      if (readUint32(view, offset) === 0x06054b50) {
        return offset;
      }
    }
    return -1;
  }

  async function inflateRaw(bytes) {
    if (typeof DecompressionStream === "undefined") {
      return null;
    }
    var stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("deflate-raw"));
    return await new Response(stream).arrayBuffer();
  }

  async function readZipBytes(bytes, depth) {
    var view = new DataView(bytes);
    var eocd = findEndOfCentralDirectory(bytes);
    if (eocd < 0) {
      return "";
    }
    var entryCount = readUint16(view, eocd + 10);
    var centralOffset = readUint32(view, eocd + 16);
    var offset = centralOffset;
    var decoder = new TextDecoder("utf-8", {fatal: false});
    var chunks = [];

    for (var index = 0; index < entryCount && offset + 46 <= bytes.byteLength; index++) {
      if (index && index % 8 === 0) {
        await new Promise(function(resolve) { setTimeout(resolve, 0); });
      }
      if (readUint32(view, offset) !== 0x02014b50) {
        break;
      }
      var flags = readUint16(view, offset + 8);
      var method = readUint16(view, offset + 10);
      var compressedSize = readUint32(view, offset + 20);
      var nameLength = readUint16(view, offset + 28);
      var extraLength = readUint16(view, offset + 30);
      var commentLength = readUint16(view, offset + 32);
      var localOffset = readUint32(view, offset + 42);
      var name = decoder.decode(bytes.slice(offset + 46, offset + 46 + nameLength));
      var lowerName = name.toLowerCase();
      offset += 46 + nameLength + extraLength + commentLength;

      var isNestedZip = lowerName.endsWith(".zip") && depth < 3;
      var isRelevantText = lowerName.endsWith(".txt") || lowerName.indexOf("bugreport") >= 0 || lowerName.indexOf("dumpstate_board") >= 0;
      if ((flags & 1) || (!isNestedZip && !isRelevantText)) {
        continue;
      }
      if (localOffset + 30 > bytes.byteLength || readUint32(view, localOffset) !== 0x04034b50) {
        continue;
      }
      var localNameLength = readUint16(view, localOffset + 26);
      var localExtraLength = readUint16(view, localOffset + 28);
      var dataStart = localOffset + 30 + localNameLength + localExtraLength;
      var compressed = bytes.slice(dataStart, dataStart + compressedSize);
      var content = null;
      if (method === 0) {
        content = compressed;
      } else if (method === 8) {
        content = await inflateRaw(compressed);
      }
      if (content) {
        if (isNestedZip) {
          var nestedText = await readZipBytes(content, depth + 1);
          if (nestedText) {
            chunks.push("\n===== " + name + " =====\n");
            chunks.push(nestedText);
          }
        } else {
          chunks.push("\n===== " + name + " =====\n");
          chunks.push(decoder.decode(content));
        }
      }
    }
    return chunks.join("\n");
  }

  async function readZipText(file) {
    return await readZipBytes(await file.arrayBuffer(), 0);
  }

  async function readLogText(file) {
    if (!file) {
      return "";
    }
    if (file.name.toLowerCase().endsWith(".zip")) {
      return await readZipText(file);
    }
    return await file.text();
  }

  function parseSignals(text) {
    var result = {
      capacity: {estimated: null, last: null, min: null, max: null},
      brightness: [],
      thermal: [],
      volume: [],
      warnings: []
    };
    var brightnessRe = /BrightnessEvent:\s+brt=([-+]?\d+(?:\.\d+)?)\s*\(([-+]?\d+(?:\.\d+)?)%\),\s*nits=\s*([-+]?\d+(?:\.\d+)?).*?reason=([^,]+).*?state=([^,]+)/i;
    var thermalRe = /^(.*?)(?:\[(?:brigntness|brightness)\s+(-?\d+)\])\s*\[(?:dbv_brigntness|dbv_brightness)\s+(-?\d+)\]/i;
    var volumeRe = /(?:(?:sending\s+)?VOLUME_CHANGED\s+stream:|setStreamVolume\(stream:)(STREAM_[A-Z_]+)\s+index:(-?\d+).*?(?:was:|oldIndex:)\s*(-?\d+)/i;
    var volumeChangedRe = /volume_changed:\s*\[\s*(\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)(?:\s*,\s*([^\]]+))?\s*\]/i;
    var volumeSnapshotRe = /(STREAM_[A-Z_]+):\s*(-?\d+)\s*\[\s*(-?\d+)\.\.(-?\d+)\s*\]/gi;
    var streamNames = {
      0: "STREAM_VOICE_CALL",
      1: "STREAM_SYSTEM",
      2: "STREAM_RING",
      3: "STREAM_MUSIC",
      4: "STREAM_ALARM",
      5: "STREAM_NOTIFICATION",
      6: "STREAM_BLUETOOTH_SCO",
      7: "STREAM_SYSTEM_ENFORCED",
      8: "STREAM_DTMF",
      9: "STREAM_TTS",
      10: "STREAM_ACCESSIBILITY",
      11: "STREAM_ASSISTANT"
    };
    var capacityRe = /(Estimated|Last learned|Min learned|Max learned) battery capacity:\s+(\d+)\s*mAh/gi;
    var capacityKeys = {
      "estimated": "estimated",
      "last learned": "last",
      "min learned": "min",
      "max learned": "max"
    };
    var volumeMaximums = {};
    var snapshotMatch;
    while ((snapshotMatch = volumeSnapshotRe.exec(text)) !== null) {
      volumeMaximums[snapshotMatch[1].toUpperCase()] = Number(snapshotMatch[4]);
    }

    var capacityMatch;
    while ((capacityMatch = capacityRe.exec(text)) !== null) {
      result.capacity[capacityKeys[capacityMatch[1].toLowerCase()]] = Number(capacityMatch[2]);
    }

    var lineRe = /^[^\r\n]*(?:BrightnessEvent:|\[(?:brigntness|brightness)\s+-?\d+\]\s*\[(?:dbv_brigntness|dbv_brightness)\s+-?\d+\]|volume_changed:|VOLUME_CHANGED\s+stream:|setStreamVolume\(stream:)[^\r\n]*$/gim;
    var lineMatch;
    while ((lineMatch = lineRe.exec(text)) !== null) {
      var line = lineMatch[0];
      var brightnessMatch = brightnessRe.exec(line);
      if (brightnessMatch) {
        result.brightness.push({
          timestamp: (line.match(/^\s*(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:[.:]\d{3})?)/) || [""])[1],
          percent: Number(brightnessMatch[2]),
          nits: Number(brightnessMatch[3]),
          reason: brightnessMatch[4].trim(),
          state: brightnessMatch[5].trim()
        });
      }

      var thermalMatch = thermalRe.exec(line);
      if (thermalMatch) {
        result.thermal.push({
          timestamp: thermalMatch[1].trim(),
          brightness: Number(thermalMatch[2]),
          dbv: Number(thermalMatch[3])
        });
      }

      var volumeMatch = volumeRe.exec(line);
      if (volumeMatch) {
        result.volume.push({
          stream: volumeMatch[1].toUpperCase(),
          index: Number(volumeMatch[2]),
          previous: Number(volumeMatch[3]),
          max: volumeMaximums[volumeMatch[1].toUpperCase()] == null ? null : volumeMaximums[volumeMatch[1].toUpperCase()],
          caller: "",
          timestamp: (line.match(/^\s*(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:[.:]\d{3})?)/) || [""])[1]
        });
      } else {
        var volumeChangedMatch = volumeChangedRe.exec(line);
        if (volumeChangedMatch) {
          result.volume.push({
            stream: streamNames[Number(volumeChangedMatch[1])] || "STREAM_" + volumeChangedMatch[1],
            index: Number(volumeChangedMatch[2]),
            previous: Number(volumeChangedMatch[3]),
            max: Number(volumeChangedMatch[4]),
            caller: (volumeChangedMatch[5] || "").trim(),
            timestamp: (line.match(/^\s*(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:[.:]\d{3})?)/) || [""])[1]
          });
        }
      }
    }
    return result;
  }

  function parseSubsystemStates(text) {
    var snapshots = [];
    var currentWallTime = "";
    var subsystemRe = /\[([0-9]+\.[0-9]+)\][^\r\n]*soc_rpmh_master_print_one:\s+([a-z0-9_]+):.*?sleep increased:\s*(\d+)\s*:\s*(\d+)/i;
    var wallTimeRe = /\[(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?)\]/;
    var lines = String(text || "").split(/\r?\n/);
    lines.forEach(function(line) {
      var wallTimeMatch = wallTimeRe.exec(line);
      if (wallTimeMatch && line.indexOf("soc_rpmh_master_print_one") < 0) {
        currentWallTime = wallTimeMatch[1];
      }
      var match = subsystemRe.exec(line);
      if (!match) {
        return;
      }
      var uptime = Number(match[1]);
      var name = match[2].toLowerCase();
      var sleepCount = Number(match[3]);
      var sleepDurationNs = Number(match[4]);
      var snapshot = snapshots.length ? snapshots[snapshots.length - 1] : null;
      var sameSnapshot = snapshot &&
        ((currentWallTime && snapshot.wallTime === currentWallTime) ||
          (!currentWallTime && Math.abs(snapshot.uptime - uptime) < 0.05)) &&
        Math.abs(snapshot.uptime - uptime) < 0.5;
      if (!sameSnapshot) {
        snapshot = {
          uptime: uptime,
          wallTime: currentWallTime,
          values: {}
        };
        snapshots.push(snapshot);
      }
      snapshot.uptime = Math.max(snapshot.uptime, uptime);
      snapshot.values[name] = {
        sleeping: sleepCount > 0 || sleepDurationNs > 0,
        sleepCount: sleepCount,
        sleepDurationNs: sleepDurationNs
      };
    });
    return snapshots;
  }

  function subsystemLabel(name) {
    var labels = {
      apss: "APSS",
      adsp: "ADSP",
      adsp_island: "ADSP island",
      modem: "Modem",
      wpss: "WPSS / WLAN",
      cdsp: "CDSP",
      aosd: "AOSD",
      cxsd: "CXSD",
      ddr: "DDR"
    };
    return labels[name] || name.toUpperCase();
  }

  function subsystemCell(value) {
    if (!value) {
      return '<span class="subsystem-state-missing">N/A</span>';
    }
    var state = value.sleeping ? "Sleep" : "Active";
    var stateClass = value.sleeping ? "sleeping" : "active";
    var durationMs = value.sleepDurationNs / 1000000;
    return '<span class="subsystem-state-' + stateClass + '">' + state + '</span>' +
      '<small>count=' + value.sleepCount + ', ' + numberText(durationMs, 2) + ' ms</small>';
  }

  function renderSubsystemStatePanel() {
    var content = document.querySelector("#subsystem-state-content");
    if (!content) {
      return;
    }
    if (!timelineSignals.length) {
      content.innerHTML = '<p class="subsystem-state-empty">Upload a bugreport to view subsystem sleep snapshots.</p>';
      return;
    }
    var html = '<p class="subsystem-state-note">Sleep is inferred from each xiaomi_power snapshot: a positive sleep count or sleep duration means the subsystem entered sleep during that interval.</p>';
    timelineSignals.forEach(function(item) {
      var snapshots = item.subsystemStates || [];
      html += '<h4>' + escapeHtml(item.label || "Bugreport") + '</h4>';
      if (!snapshots.length) {
        html += '<p class="subsystem-state-empty">No RPMH subsystem sleep snapshots were found.</p>';
        return;
      }
      var names = [];
      snapshots.forEach(function(snapshot) {
        Object.keys(snapshot.values).forEach(function(name) {
          if (names.indexOf(name) < 0) {
            names.push(name);
          }
        });
      });
      var preferredOrder = ["apss", "adsp_island", "adsp", "wpss", "modem", "cdsp", "aosd", "cxsd", "ddr"];
      names.sort(function(left, right) {
        var leftIndex = preferredOrder.indexOf(left);
        var rightIndex = preferredOrder.indexOf(right);
        return (leftIndex < 0 ? 100 : leftIndex) - (rightIndex < 0 ? 100 : rightIndex);
      });
      html += '<div class="table-responsive"><table class="table table-condensed table-striped subsystem-state-table"><thead><tr>' +
        '<th>Timestamp</th><th>Uptime (s)</th>' +
        names.map(function(name) { return '<th>' + escapeHtml(subsystemLabel(name)) + '</th>'; }).join("") +
        '</tr></thead><tbody>';
      snapshots.forEach(function(snapshot) {
        html += '<tr><td>' + escapeHtml(snapshot.wallTime || "N/A") + '</td>' +
          '<td>' + (snapshot.uptime == null ? "N/A" : numberText(snapshot.uptime, 3)) + '</td>' +
          names.map(function(name) { return '<td>' + subsystemCell(snapshot.values[name]) + '</td>'; }).join("") +
          '</tr>';
      });
      html += '</tbody></table></div>';
    });
    content.innerHTML = html;
    content.setAttribute("data-powerai-rendered", "true");
  }

  function parseTimeZoneOffset(text, extent) {
    var explicit = text.match(/(?:dumpstate|Dump time):[^\r\n]*?(?:GMT)?([+-])(\d{2}):?(\d{2})/i);
    if (explicit) {
      return explicit[1] + explicit[2] + ":" + explicit[3];
    }
    var dump = text.match(/(?:dumpstate|Dump time):\s*(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,3}))?/i);
    if (dump && extent && isFinite(extent.max)) {
      var milliseconds = Date.UTC(Number(dump[1]), Number(dump[2]) - 1, Number(dump[3]),
        Number(dump[4]), Number(dump[5]), Number(dump[6]), Number((dump[7] || "0").padEnd(3, "0")));
      var offsetHours = Math.round((milliseconds - extent.max) / 3600000);
      if (offsetHours >= -14 && offsetHours <= 14) {
        var sign = offsetHours < 0 ? "-" : "+";
        var absoluteHours = Math.abs(offsetHours);
        return sign + String(absoluteHours).padStart(2, "0") + ":00";
      }
    }
    return "+00:00";
  }

  function parseReportYear(text) {
    var match = text.match(/(?:dumpstate:\s*|Dump time:\s*)(\d{4})-(\d{2})-(\d{2})/i);
    return match ? Number(match[1]) : new Date().getFullYear();
  }

  function parseEventTime(timestamp, context, extent) {
    var match = timestamp.match(/^(\d{2})-(\d{2})\s+(\d{2}):(\d{2}):(\d{2})(?:[.:](\d{3}))?/);
    if (!match) {
      return null;
    }
    var datum = context.datum || {};
    var signals = context.signals || {};
    var month = Number(match[1]);
    var reportDate = new Date(extent.max);
    var year = reportDate.getUTCFullYear();
    var reportMonth = reportDate.getUTCMonth() + 1;
    var reportMatch = String(signals.reportTimestamp || "").match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,3}))?/);
    if (reportMatch) {
      year = Number(reportMatch[1]);
      reportMonth = Number(reportMatch[2]);
    }
    var location = datum.location;
    if (location && window.moment && moment.tz) {
      var reportMoment = moment.tz(extent.max, location);
      if (!reportMatch) {
        year = reportMoment.year();
        reportMonth = reportMoment.month() + 1;
      }
    }
    if (month > reportMonth + 6) {
      year--;
    } else if (month + 6 < reportMonth) {
      year++;
    }
    var values = [
      year,
      month - 1,
      Number(match[2]),
      Number(match[3]),
      Number(match[4]),
      Number(match[5]),
      Number(match[6] || 0)
    ];
    var timezoneOffset = signals.timezoneOffset || "";
    if (!timezoneOffset && reportMatch) {
      var reportUtc = Date.UTC(
        Number(reportMatch[1]), Number(reportMatch[2]) - 1, Number(reportMatch[3]),
        Number(reportMatch[4]), Number(reportMatch[5]), Number(reportMatch[6]),
        Number((reportMatch[7] || "0").padEnd(3, "0"))
      );
      var offsetMinutes = Math.round((reportUtc - extent.max) / (15 * 60 * 1000)) * 15;
      if (offsetMinutes >= -14 * 60 && offsetMinutes <= 14 * 60) {
        var offsetSign = offsetMinutes < 0 ? "-" : "+";
        var absoluteMinutes = Math.abs(offsetMinutes);
        timezoneOffset = offsetSign + String(Math.floor(absoluteMinutes / 60)).padStart(2, "0") + ":" + String(absoluteMinutes % 60).padStart(2, "0");
      }
    }
    var value;
    if (timezoneOffset) {
      var iso = year + "-" + match[1] + "-" + match[2] + "T" + match[3] + ":" + match[4] + ":" + match[5] + "." + (match[6] || "000") + timezoneOffset;
      value = Date.parse(iso);
    } else {
      value = location && window.moment && moment.tz
        ? moment.tz(values, location).valueOf()
        : Date.UTC.apply(Date, values);
    }
    return isFinite(value) ? value : null;
  }

  function getBatteryHistoryLog(datum) {
    if (!datum || !datum.historianV2Logs) {
      return null;
    }
    for (var index = 0; index < datum.historianV2Logs.length; index++) {
      if (datum.historianV2Logs[index].source === "Battery History") {
        return datum.historianV2Logs[index];
      }
    }
    return null;
  }

  function getNativeBrightness(datum) {
    var log = getBatteryHistoryLog(datum);
    if (!log || !log.csv) {
      return null;
    }
    var latestValue = null;
    var latestTime = -1;
    log.csv.split(/\r?\n/).forEach(function(line) {
      var columns = line.split(",");
      if (columns.length < 5 || columns[0] !== "Brightness") {
        return;
      }
      var endTime = Number(columns[3]);
      var value = Number(columns[4]);
      if (isFinite(endTime) && isFinite(value) && endTime >= latestTime) {
        latestTime = endTime;
        latestValue = value;
      }
    });
    if (latestValue == null) {
      return null;
    }
    var labels = ["dark", "dim", "medium", "light", "bright"];
    return {
      level: latestValue,
      label: labels[latestValue] || "level " + latestValue
    };
  }

  function getBatteryHistoryExtent(log) {
    if (!log || !log.csv) {
      return null;
    }
    var min = Infinity;
    var max = 0;
    var match;
    var intervalRe = /^[^,\r\n]+,[^,\r\n]+,(-?\d+),(-?\d+),/gm;
    while ((match = intervalRe.exec(log.csv)) !== null) {
      var start = Number(match[1]);
      var end = Number(match[2]);
      if (start >= 0) {
        min = Math.min(min, start);
        max = Math.max(max, start);
      }
      if (end >= 0) {
        min = Math.min(min, end);
        max = Math.max(max, end);
      }
    }
    return isFinite(min) && max > min ? {min:min, max:max} : null;
  }

  function makeTimelineEntries(events, context, extent, valueKey) {
    if (!extent) {
      return [];
    }
    var entries = events.map(function(event) {
      return {time:parseEventTime(event.timestamp, context, extent), value:event[valueKey]};
    }).filter(function(event) {
      return event.time != null && isFinite(event.value);
    }).sort(function(left, right) {
      return left.time - right.time;
    });
    var deduped = [];
    entries.forEach(function(entry) {
      if (deduped.length && deduped[deduped.length - 1].time === entry.time) {
        deduped[deduped.length - 1] = entry;
      } else {
        deduped.push(entry);
      }
    });
    var visible = deduped.filter(function(entry) {
      return entry.time < extent.max;
    });
    if (!visible.length) {
      return [];
    }
    var seed = null;
    deduped.forEach(function(entry) {
      if (entry.time <= extent.min) {
        seed = entry;
      }
    });
    var points = [];
    if (seed) {
      points.push({time:extent.min, value:seed.value});
    }
    visible.forEach(function(entry) {
      if (entry.time >= extent.min) {
        points.push(entry);
      }
    });
    return points.map(function(entry, index) {
      var nextTime = index + 1 < points.length ? points[index + 1].time : extent.max;
      return {startTime:Math.max(extent.min, entry.time), endTime:Math.min(extent.max, nextTime), value:entry.value};
    }).filter(function(entry) {
      return entry.endTime > entry.startTime;
    });
  }

  function appendCsvMetric(log, name, type, entries) {
    if (!log || !entries.length) {
      return;
    }
    var lines = entries.map(function(entry) {
      return name + "," + type + "," + entry.startTime + "," + entry.endTime + "," + entry.value + ",";
    });
    log.csv += lines.join("\n") + "\n";
  }

  function volumeMetricName(stream, max, snapshot) {
    var label = stream.replace(/^STREAM_/, "");
    if (snapshot) {
      return TIMELINE_METRICS.volumePrefix + label + (max ? " (snapshot/max " + max + ")" : " (snapshot)");
    }
    return TIMELINE_METRICS.volumePrefix + label + (max ? " (current/max " + max + ")" : " (current)");
  }

  function addTimelineMetrics(datum, signals) {
    var log = getBatteryHistoryLog(datum);
    if (!log || !signals) {
      return;
    }
    var extent = getBatteryHistoryExtent(log);
    if (!extent) {
      return;
    }
    var context = {datum:datum, signals:signals};
    appendCsvMetric(log, TIMELINE_METRICS.brightnessNits, "float", makeTimelineEntries(signals.brightness, context, extent, "nits"));
    appendCsvMetric(log, TIMELINE_METRICS.brightnessPercent, "float", makeTimelineEntries(signals.brightness, context, extent, "percent"));

    var volumeGroups = {};
    signals.volume.forEach(function(event) {
      var max = event.max == null ? 0 : event.max;
      var key = event.stream + ":" + max;
      if (!volumeGroups[key]) {
        volumeGroups[key] = {stream:event.stream, max:max, snapshot:true, events:[]};
      }
      volumeGroups[key].snapshot = volumeGroups[key].snapshot && !!event.snapshot;
      volumeGroups[key].events.push(event);
    });
    Object.keys(volumeGroups).forEach(function(key) {
      var group = volumeGroups[key];
      var name = volumeMetricName(group.stream, group.max, group.snapshot);
      var entries = makeTimelineEntries(group.events, context, extent, "index");
      if (!entries.length && group.snapshot && group.events.length) {
        entries = [{startTime:extent.min, endTime:extent.max, value:group.events[0].index}];
      }
      appendCsvMetric(log, name, "float", entries);
    });
  }

  function installTimelineMetricConfigs() {
    if (!window.historian || !historian.metrics || !historian.LevelConfigs) {
      return;
    }
    if (!historian.metrics._customTimelineMetricsInstalled) {
      var originalDiscontinuous = historian.metrics.isDiscontinuousLevelGroup;
      historian.metrics.isDiscontinuousLevelGroup = function(name) {
        return name === TIMELINE_METRICS.brightnessNits || name === TIMELINE_METRICS.brightnessPercent || name.indexOf(TIMELINE_METRICS.volumePrefix) === 0 || originalDiscontinuous(name);
      };
      historian.metrics._customTimelineMetricsInstalled = true;
    }
    if (historian.LevelConfigs.prototype._customTimelineConfigInstalled) {
      return;
    }
    var originalGetConfig = historian.LevelConfigs.prototype.getConfig;
    historian.LevelConfigs.prototype.getConfig = function(name, isRateOfChange, data) {
      var config = originalGetConfig.call(this, name, isRateOfChange, data);
      if (name === TIMELINE_METRICS.brightnessNits) {
        config.levelDisplayText = "Brightness (nits)";
        config.legendText = "Brightness (nits)";
        config.customDesc = function(index, start) {
          return "Brightness: " + Number(start).toFixed(2) + " nit";
        };
      } else if (name === TIMELINE_METRICS.brightnessPercent) {
        config.levelDisplayText = "Brightness (%)";
        config.legendText = "Brightness (%)";
        config.yDomain = {min:0, max:100};
        config.customDesc = function(index, start) {
          return "Brightness: " + Number(start).toFixed(1) + "%";
        };
      } else if (name.indexOf(TIMELINE_METRICS.volumePrefix) === 0) {
        var maxMatch = name.match(/\((?:current|snapshot)\/max\s+(\d+)\)$/);
        var max = maxMatch ? Number(maxMatch[1]) : null;
        config.levelDisplayText = name;
        config.legendText = name;
        if (max != null) {
          config.yDomain = {min:0, max:max};
        }
        config.customDesc = function(index, start) {
          var current = Number(start);
          return max != null ? name + ": " + current + "/" + max + " (" + (100 * current / max).toFixed(1) + "%)" : name + ": " + current;
        };
      }
      return config;
    };
    historian.LevelConfigs.prototype._customTimelineConfigInstalled = true;
  }

  function ensureTimelineMetricOptions() {
    var names = [
      TIMELINE_METRICS.brightnessNits,
      TIMELINE_METRICS.brightnessPercent
    ];
    var volumeNames = {};
    timelineSignals.forEach(function(item) {
      var groups = {};
      item.signals.volume.forEach(function(event) {
        var max = event.max == null ? 0 : event.max;
        var name = volumeMetricName(event.stream, max, !!event.snapshot);
        groups[name] = true;
      });
      Object.keys(groups).forEach(function(name) {
        volumeNames[name] = true;
      });
    });
    names = names.concat(Object.keys(volumeNames));
    $("select.line-overlay-metrics").each(function() {
      var select = this;
      var existing = {};
      $(select).find("option").each(function() {
        existing[$(this).val()] = true;
      });
      names.forEach(function(name) {
        if (!existing[name]) {
          $(select).append($('<option></option>').attr("value", name).text(name));
        }
      });
    });
    installMetricDropdownGuard();
  }

  function installMetricDropdownGuard() {
    $("select.line-overlay-metrics").each(function() {
      var select = this;
      $(select).off("select2-open.customHistorian").on("select2-open.customHistorian", function() {
        setTimeout(function() {
          var container = $(select).next(".select2-container");
          var instance = container.data("select2");
          var drop = container.find(".select2-drop");
          if (!drop.length) {
            return;
          }
          var viewportWidth = Math.max(document.documentElement.clientWidth || 0, window.innerWidth || 0);
          var width = Math.min(320, Math.max(220, viewportWidth - 32));
          drop.css({width: width + "px", maxWidth: width + "px"});
          drop.find(".select2-result-label").css({
            whiteSpace: "normal",
            overflowWrap: "anywhere",
            wordBreak: "break-word"
          });
          if (instance && typeof instance.positionDropdown === "function") {
            instance.positionDropdown();
          }
        }, 0);
      });
    });
  }

  function latest(items) {
    return items.length ? items[items.length - 1] : null;
  }

  function latestScreenOnBrightness(items) {
    for (var index = items.length - 1; index >= 0; index--) {
      var item = items[index];
      if (item.state.toUpperCase() !== "OFF" && item.reason.toLowerCase() !== "screen_off") {
        return item;
      }
    }
    return latest(items);
  }

  function signalCard(title, body) {
    return '<div class="historian-signal-card"><div class="historian-signal-title">' + title + '</div>' + body + '</div>';
  }

  function renderSignals(signals, filename, capacityFromHistorian) {
    var capacity = signals.capacity;
    var capacityValue = capacity.estimated || capacity.last || capacity.max || capacity.min || capacityFromHistorian || null;
    var brightness = latestScreenOnBrightness(signals.brightness);
    var lastBrightness = latest(signals.brightness);
    var thermal = latest(signals.thermal);
    var volume = latest(signals.volume);
    var capacityBody = '<div class="historian-signal-value">' + (capacityValue ? escapeHtml(capacityValue + " mAh") : "N/A") + '</div>' +
      '<table class="historian-signal-table"><tbody>' +
      '<tr><td>Estimated</td><td>' + (capacity.estimated || "N/A") + ' mAh</td></tr>' +
      '<tr><td>Last learned</td><td>' + (capacity.last || "N/A") + ' mAh</td></tr>' +
      '<tr><td>Min / Max learned</td><td>' + (capacity.min || "N/A") + ' / ' + (capacity.max || "N/A") + ' mAh</td></tr>' +
      '</tbody></table>';
    var brightnessBody = brightness
      ? '<div class="historian-signal-value">' + numberText(brightness.percent, 1) + '% · ' + numberText(brightness.nits, 2) + ' nit</div>' +
        '<div class="historian-signal-muted">' + escapeHtml(brightness.timestamp) + ' · ' + escapeHtml(brightness.state) + ' · ' + escapeHtml(brightness.reason) + '</div>'
      : signals.nativeBrightness
        ? '<div class="historian-signal-value">' + escapeHtml(signals.nativeBrightness.label) + '</div>' +
          '<div class="historian-signal-muted">Battery Historian brightness level ' + signals.nativeBrightness.level + '</div>'
        : '<div class="historian-signal-value">N/A</div>';
    if (lastBrightness && lastBrightness !== brightness) {
      brightnessBody += '<div class="historian-signal-muted">last event: ' + numberText(lastBrightness.percent, 1) + '% · ' + numberText(lastBrightness.nits, 2) + ' nit · ' + escapeHtml(lastBrightness.state) + '</div>';
    }
    if (thermal) {
      brightnessBody += '<div class="historian-signal-muted">thermal brightness=' + thermal.brightness + ' · dbv_brightness=' + thermal.dbv + '</div>';
    }
    var volumeBody = volume
      ? '<div class="historian-signal-value">' + escapeHtml(volume.stream.replace("STREAM_", "")) + ' · ' + volume.index + (volume.max != null ? ' / ' + volume.max : '') + '</div>' +
        '<div class="historian-signal-muted">was ' + volume.previous + (volume.caller ? ' · ' + escapeHtml(volume.caller) : '') + ' · ' + escapeHtml(volume.timestamp) + '</div>'
      : '<div class="historian-signal-value">N/A</div>';
    return '<div class="historian-signal-side"><h4>' + escapeHtml(filename || "Bugreport") + '</h4><div class="row">' +
      '<div class="col-sm-4">' + signalCard("Battery capacity", capacityBody) + '</div>' +
      '<div class="col-sm-4">' + signalCard("Brightness / nits", brightnessBody) + '</div>' +
      '<div class="col-sm-4">' + signalCard("Volume", volumeBody) + '</div>' +
      '</div><div class="historian-signal-muted">Brightness events: ' + signals.brightness.length + ' · Volume events: ' + signals.volume.length + '</div></div>';
  }

  async function addSignalPanel() {
    if (enhanced || !document.querySelector("#panel-historian")) {
      return;
    }
    enhanced = true;
    var panel = document.createElement("div");
    panel.id = "panel-historian-signals";
    panel.className = "col-xs-12";
    panel.innerHTML = '<div class="panel panel-default historian-signal-panel"><div class="panel-heading"><strong>设备信号</strong><span class="historian-signal-muted"> BrightnessEvent / thermal DBV / AudioService / battery capacity</span></div><div class="panel-body"><div class="historian-signal-loading">正在读取亮度、音量和电池容量...</div></div></div>';
    var content = document.querySelector("#content .row") || document.querySelector("#body-contents .row");
    if (!content) {
      enhanced = false;
      return;
    }
    var firstPanel = content.querySelector("#panel-fileinfo");
    if (firstPanel && firstPanel.parentElement) {
      content.insertBefore(panel, firstPanel.parentElement);
    } else {
      content.insertBefore(panel, content.firstChild);
    }

    if (!timelineSignals.length) {
      panel.querySelector(".panel-body").innerHTML = '<div class="historian-signal-muted">当前结果没有保留原始文件，原生 Historian 解析不受影响。</div>';
      return;
    }
    var html = "";
    for (var index = 0; index < timelineSignals.length; index++) {
      var item = timelineSignals[index];
      try {
        var signals = item.signals;
        html += renderSignals(signals, item.label, item.capacity);
      } catch (error) {
        html += '<div class="historian-signal-muted">无法读取 ' + escapeHtml(item.label) + ' 的扩展信号：' + escapeHtml(error.message) + '</div>';
      }
    }
    panel.querySelector(".panel-body").innerHTML = html;
  }

  function delay(milliseconds) {
    return new Promise(function(resolve) { setTimeout(resolve, milliseconds); });
  }

  async function analyzeHistorianFile(file, fileIndex) {
    var formData = new FormData();
    formData.append("normal_br", file, file.name);
    formData.append("analysis_type", "historian");
    var uploadResponse = await fetch("/api/upload", {
      method: "POST",
      body: formData
    });
    if (!uploadResponse.ok) {
      throw new Error("Power Analyzer upload failed: HTTP " + uploadResponse.status);
    }
    var uploadJson = await uploadResponse.json();
    if (!uploadJson.job_id) {
      throw new Error("Power Analyzer did not return a job ID");
    }

    var deadline = Date.now() + EXTENDED_ANALYSIS_TIMEOUT_MS;
    while (Date.now() < deadline) {
      var resultResponse = await fetch("/api/result/" + encodeURIComponent(uploadJson.job_id), {
        cache: "no-store"
      });
      if (!resultResponse.ok) {
        throw new Error("Power Analyzer status failed: HTTP " + resultResponse.status);
      }
      var job = await resultResponse.json();
      if (job.status === "done") {
        return job.result && job.result.device_signals ? job.result.device_signals.normal : {};
      }
      if (job.status === "error") {
        throw new Error(job.error || "Power Analyzer signal parsing failed");
      }
      var percent = Math.max(1, Math.round(Number(job.progress || 0) * 100));
      showEnhancementStatus("Power AI is analyzing extended signals for file " + (fileIndex + 1) + ": " + percent + "%", false);
      await delay(500);
    }
    throw new Error("Power Analyzer signal parsing timed out");
  }

  function startSignalAnalysis() {
    var inputFiles = [];
    if (files.bugreport) inputFiles.push(files.bugreport);
    if (files.bugreport2) inputFiles.push(files.bugreport2);
    if (!inputFiles.length) {
      return Promise.resolve([]);
    }
    return Promise.all(inputFiles.map(function(file, index) {
      return analyzeHistorianFile(file, index);
    }));
  }

  function signalsFromAnalyzer(rawSignals, datum) {
    rawSignals = rawSignals || {};
    var capacityValue = rawSignals.capacity_mah || datum.deviceCapacity || null;
    var volume = (rawSignals.volume_events || []).map(function(event) {
      return {
        timestamp: event.timestamp || "",
        stream: event.stream || "STREAM_UNKNOWN",
        index: event.index,
        previous: event.previous_index,
        max: event.max_index,
        caller: event.caller || "",
        snapshot: false
      };
    });
    var streamsWithEvents = {};
    volume.forEach(function(event) {
      streamsWithEvents[event.stream] = true;
    });
    Object.keys(rawSignals.volume_streams || {}).forEach(function(stream) {
      if (streamsWithEvents[stream]) {
        return;
      }
      var snapshot = rawSignals.volume_streams[stream] || {};
      volume.push({
        timestamp: "",
        stream: stream,
        index: snapshot.index,
        previous: snapshot.index,
        max: snapshot.max_index,
        caller: "AudioService snapshot",
        snapshot: true
      });
    });
    return {
      reportTimestamp: rawSignals.report_timestamp || "",
      timezoneOffset: rawSignals.timezone_offset || "",
      capacity: {
        estimated: rawSignals.estimated_capacity_mah || null,
        last: rawSignals.last_learned_capacity_mah || null,
        min: rawSignals.min_learned_capacity_mah || null,
        max: rawSignals.max_learned_capacity_mah || null
      },
      brightness: rawSignals.brightness_events || [],
      thermal: (rawSignals.thermal_brightness_samples || []).map(function(sample) {
        return {
          timestamp: sample.timestamp || "",
          brightness: sample.brightness,
          dbv: sample.dbv_brightness
        };
      }),
      volume: volume,
      warnings: [],
      capacityValue: capacityValue,
      nativeBrightness: getNativeBrightness(datum)
    };
  }

  async function prepareHistorianResponse(xhr) {
    var json = xhr && xhr.responseJSON;
    if (!json || !json.UploadResponse) {
      return;
    }
    enhanced = false;
    timelineSignals = [];
    var responseData = json.UploadResponse;
    var inputFiles = [];
    if (files.bugreport) inputFiles.push(files.bugreport);
    if (files.bugreport2) inputFiles.push(files.bugreport2);
    var analyzedFiles = await (signalAnalysisPromise || startSignalAnalysis());
    signalAnalysisPromise = null;
    for (var index = 0; index < responseData.length && index < inputFiles.length; index++) {
      var file = inputFiles[index];
      var rawSignals = analyzedFiles[index] || {};
      var signals = signalsFromAnalyzer(rawSignals, responseData[index]);
      addTimelineMetrics(responseData[index], signals);
      timelineSignals.push({
        file:file,
        label:file.name,
        signals:signals,
        subsystemStates:rawSignals.subsystem_states || [],
        capacity:signals.capacityValue
      });
    }
    installTimelineMetricConfigs();
  }

  function uploadErrorMessage(xhr) {
    if (!xhr || xhr.status === 0) {
      return "Upload did not complete. Check the local Power AI service and try again.";
    }
    var detail = xhr.statusText || "HTTP " + xhr.status;
    if (xhr.responseText) {
      detail = xhr.responseText.substring(0, 500);
    }
    return "Battery Historian could not parse this report (" + detail + ").";
  }

  function showUploadError(xhr) {
    if (uploadStatusTimer) {
      clearInterval(uploadStatusTimer);
      uploadStatusTimer = null;
    }
    $("#processingError").text(uploadErrorMessage(xhr)).show();
    $("form").show();
    $(".progress").hide();
  }

  function startUploadStatusTimer() {
    if (uploadStatusTimer) {
      clearInterval(uploadStatusTimer);
    }
    var startedAt = Date.now();
    var bar = $(".progress-bar");
    bar.css("width", "8%").attr("aria-valuenow", "8").text("Uploading report...");
    uploadStatusTimer = setInterval(function() {
      var currentBar = $(".progress-bar");
      if (!currentBar.length || !currentBar.closest(".progress").is(":visible")) {
        clearInterval(uploadStatusTimer);
        uploadStatusTimer = null;
        return;
      }
      var seconds = Math.max(1, Math.round((Date.now() - startedAt) / 1000));
      var currentText = currentBar.text();
      if (currentText.indexOf("Uploading:") === 0 && currentText.indexOf("100%") < 0) {
        return;
      }
      currentBar.css("width", "100%").attr("aria-valuenow", "100")
        .text("Analyzing... " + seconds + "s (large reports may take several minutes)");
    }, 1000);
  }

  function showEnhancementStatus(text, isError) {
    var status = document.querySelector("#powerai-enhancement-status");
    if (!status) {
      var host = document.querySelector("#historian-result-content") || document.querySelector("#content");
      if (!host) {
        return;
      }
      status = document.createElement("div");
      status.id = "powerai-enhancement-status";
      status.className = "alert alert-info";
      host.insertBefore(status, host.firstChild);
    }
    status.className = "alert " + (isError ? "alert-warning" : "alert-info");
    status.textContent = text;
  }

  function normalizeAnalysisSidebar(sidebar) {
    if (!sidebar) {
      return;
    }

    var entries = [
      { mode: "problem", label: "Power Analyzer", icon: "⚡", title: "Power Analyzer" },
      { mode: "feedback", label: "用户反馈分析", icon: "💬", title: "用户反馈分析" },
      { mode: "historian", label: "Battery Historian", icon: "🔋", title: "Battery Historian" }
    ];

    sidebar.setAttribute("aria-label", "分析技能");
    var brandLogo = sidebar.querySelector(".analysis-sidebar-logo");
    if (brandLogo) {
      brandLogo.textContent = "⚡";
    }
    var brand = sidebar.querySelector(".analysis-sidebar-brand-copy");
    if (brand) {
      var brandName = brand.querySelector("strong");
      var brandSubtitle = brand.querySelector("small");
      if (brandName) {
        brandName.textContent = "Power AI";
      }
      if (brandSubtitle) {
        brandSubtitle.textContent = "功耗分析工作台";
      }
    }
    var caption = sidebar.querySelector(".analysis-sidebar-caption");
    if (caption) {
      caption.textContent = "分析技能";
    }

    entries.forEach(function(entry) {
      var item = sidebar.querySelector('.analysis-mode[data-mode="' + entry.mode + '"]');
      if (!item) {
        return;
      }
      item.title = entry.title;
      var icon = item.querySelector(".analysis-mode-icon");
      if (icon) {
        icon.className = "analysis-mode-icon";
        icon.textContent = entry.icon;
      }
      var label = item.querySelector(".analysis-mode-copy strong");
      if (label) {
        label.textContent = entry.label;
      }
      var description = item.querySelector(".analysis-mode-copy small");
      if (description) {
        description.remove();
      }
      sidebar.appendChild(item);
    });
  }

  function ensureFeedbackModeEntry() {
    var sidebar = document.querySelector("#analysis-sidebar");
    if (!sidebar) {
      return;
    }
    if (!sidebar.querySelector('.analysis-mode[data-mode="feedback"]')) {
      var button = document.createElement("button");
      button.type = "button";
      button.className = "analysis-mode feedback-analysis-link";
      button.setAttribute("data-mode", "feedback");
      button.setAttribute("aria-selected", "false");
      button.title = "用户反馈分析";
      button.innerHTML = '<span class="analysis-mode-icon" aria-hidden="true">💬</span>' +
        '<span class="analysis-mode-copy"><strong>用户反馈分析</strong></span>';
      var problemButton = sidebar.querySelector('.analysis-mode[data-mode="problem"]');
      if (problemButton && problemButton.parentNode) {
        problemButton.parentNode.insertBefore(button, problemButton.nextSibling);
      } else {
        sidebar.appendChild(button);
      }
    }
    normalizeAnalysisSidebar(sidebar);
    var shell = document.querySelector("#analysis-shell");
    if (shell && !document.querySelector("#feedback-analysis-content")) {
      var content = document.createElement("div");
      content.id = "feedback-analysis-content";
      content.style.display = "none";
      content.innerHTML = '<iframe id="feedback-analysis-frame" title="用户反馈分析" data-src="/feedback/?mode=feedback&embedded=1"></iframe>';
      shell.appendChild(content);
    }
  }

  function getResultSidebarMarkup() {
    var sidebar = document.querySelector("#analysis-sidebar");
    if (!sidebar) {
      return '<aside id="analysis-sidebar" aria-label="分析技能">' +
        '<div class="analysis-sidebar-brand"><span class="analysis-sidebar-logo" aria-hidden="true">⚡</span>' +
        '<span class="analysis-sidebar-brand-copy"><strong>Power AI</strong><small>功耗分析工作台</small></span>' +
        '<button type="button" id="analysis-sidebar-toggle" class="analysis-sidebar-toggle" aria-label="收起侧边栏" aria-expanded="true" title="收起侧边栏">' +
        '<span class="glyphicon glyphicon-chevron-left" aria-hidden="true"></span></button></div>' +
        '<div class="analysis-sidebar-caption">分析技能</div>' +
        '<button type="button" class="analysis-mode problem-analysis-link" data-mode="problem" aria-selected="false" title="Power Analyzer">' +
        '<span class="analysis-mode-icon" aria-hidden="true">⚡</span><span class="analysis-mode-copy"><strong>Power Analyzer</strong></span></button>' +
        '<button type="button" class="analysis-mode feedback-analysis-link" data-mode="feedback" aria-selected="false" title="用户反馈分析">' +
        '<span class="analysis-mode-icon" aria-hidden="true">💬</span><span class="analysis-mode-copy"><strong>用户反馈分析</strong></span></button>' +
        '<button type="button" class="analysis-mode active" data-mode="historian" aria-selected="true" title="Battery Historian">' +
        '<span class="analysis-mode-icon" aria-hidden="true">🔋</span><span class="analysis-mode-copy"><strong>Battery Historian</strong></span></button>' +
        '</aside>';
    }
    normalizeAnalysisSidebar(sidebar);
    var clone = sidebar.cloneNode(true);
    $(clone).find(".analysis-mode").removeClass("active").attr("aria-selected", "false");
    $(clone).find('.analysis-mode[data-mode="historian"]').addClass("active").attr("aria-selected", "true");
    return clone.outerHTML;
  }

  function wrapResultHtml(html) {
    if (!html || html.indexOf("analysis-results-app-shell") >= 0) {
      return html;
    }
    var host = document.createElement("div");
    host.innerHTML = html;
    if (!host.querySelector("#content")) {
      return html;
    }
    var shell = document.createElement("div");
    shell.id = "analysis-app-shell";
    shell.className = "analysis-results-app-shell";
    shell.innerHTML = getResultSidebarMarkup() +
      '<main id="analysis-main"><div id="analysis-shell" class="analysis-result-shell">' +
      '<div id="historian-result-content"></div>' +
      '<div id="problem-analysis-content" style="display:none"><iframe id="problem-analysis-frame" title="Power Analyzer" data-src="/problem/?embedded=1"></iframe></div>' +
      '<div id="feedback-analysis-content" style="display:none"><iframe id="feedback-analysis-frame" title="用户反馈分析" data-src="/feedback/?mode=feedback&embedded=1"></iframe></div>' +
      '</div></main>';
    var resultContent = shell.querySelector("#historian-result-content");
    resultContent.innerHTML = "<div class='historian-result-toolbar'><a id='new-report' class='historian-result-new-report' href='.' title='Analyze a new bugreport'><span class='glyphicon glyphicon-upload' aria-hidden='true'></span>Analyze a new bugreport</a></div>";
    while (host.firstChild) {
      resultContent.appendChild(host.firstChild);
    }
    return shell.outerHTML;
  }

  // ── Layout fixes for Historian V2 inside the Power AI shell ──────────────
  // 1. Timeline rows: Historian sizes the SVG from the panel height (600px by
  //    default) no matter how many series are shown, so 35+ rows end up ~11px
  //    apart and their labels overlap. Grow the SVG (and the panel) so every
  //    row gets TIMELINE_ROW_PX.
  // 2. Tooltips are appended to <body> and positioned with page coordinates.
  //    The Power AI shell scrolls internally (body never scrolls), so a tall
  //    tooltip runs off the bottom, stretches the body and hides under the
  //    sidebar. Clamp it into the viewport (CSS caps its size).
  var TIMELINE_ROW_PX = 16;

  function installHistorianLayoutFixes() {
    if (!window.historian) {
      return;
    }
    var Context = historian.Context;
    // Context calls getSizes_ in its constructor before it stores barData, so
    // the first layout would use the default height and jump once the row
    // count is known. Store barData first.
    if (Context && !Context._customBarDataFirst) {
      var OriginalContext = Context;
      var WrappedContext = function(container, xExtent, yDomain, barData) {
        this.barData_ = barData;
        return OriginalContext.apply(this, arguments);
      };
      WrappedContext.prototype = OriginalContext.prototype;
      Object.keys(OriginalContext).forEach(function(key) {
        WrappedContext[key] = OriginalContext[key];
      });
      WrappedContext._customBarDataFirst = true;
      historian.Context = WrappedContext;
      Context = WrappedContext;
    }
    if (Context && Context.prototype.getSizes_ && !Context.prototype._customRowSizingInstalled) {
      var originalGetSizes = Context.prototype.getSizes_;
      Context.prototype.getSizes_ = function() {
        originalGetSizes.apply(this, arguments);
        var barData = this.barData_;
        if (!barData || typeof barData.getData !== "function" || !this.svg) {
          return;
        }
        var rows = (barData.getData() || []).length;
        var margins = Context.MARGINS || {TOP: 10, BOTTOM: 55};
        var needed = rows * TIMELINE_ROW_PX + margins.TOP + margins.BOTTOM;
        var HEIGHT = historian.constants ? historian.constants.HEIGHT : 1;
        if (this.svgSize[HEIGHT] >= needed) {
          return;
        }
        this.svgSize[HEIGHT] = needed;
        this.visSize[HEIGHT] = needed - margins.TOP - margins.BOTTOM;
        this.svg.attr("height", needed);
        var body = this.panel_;
        var panel = body && body.closest ? body.closest(".panel") : null;
        if (panel && panel.length) {
          var settingsHeight = this.container_ ? this.container_.find(".settings").outerHeight() || 0 : 0;
          var chrome = Math.max(0, panel.outerHeight() - body.height());
          var target = Math.ceil(needed + settingsHeight + chrome + 8);
          if (panel.height() < target) {
            panel.css("height", target + "px");
          }
        }
      };
      Context.prototype._customRowSizingInstalled = true;
    }
    // X axis in the report time zone. Stock Historian picks ticks at UTC
    // boundaries and shifts only the label, so with Asia/Shanghai every day tick
    // reads "08 AM" and the date disappears. Pick ticks at local boundaries and
    // label them with the local date/time instead.
    if (Context && Context.prototype.renderAxes_ && !Context.prototype._customLocalTicksInstalled) {
      var originalRenderAxes = Context.prototype.renderAxes_;
      Context.prototype.renderAxes_ = function() {
        try {
          applyLocalTimeTicks(this);
        } catch (error) {
          console.warn("Local time ticks were not applied", error);
        }
        return originalRenderAxes.apply(this, arguments);
      };
      Context.prototype._customLocalTicksInstalled = true;
    }
    var Tooltip = historian.Tooltip;
    if (Tooltip && Tooltip.prototype.adjustPosition && !Tooltip.prototype._customClampInstalled) {
      var originalAdjust = Tooltip.prototype.adjustPosition;
      Tooltip.prototype.adjustPosition = function() {
        originalAdjust.apply(this, arguments);
        var tooltip = this.tooltip_;
        if (!tooltip || !tooltip.length) {
          return;
        }
        var margin = 4;
        var scrollX = window.pageXOffset || 0;
        var scrollY = window.pageYOffset || 0;
        var viewportWidth = document.documentElement.clientWidth || window.innerWidth;
        var viewportHeight = document.documentElement.clientHeight || window.innerHeight;
        var width = tooltip.outerWidth();
        var height = tooltip.outerHeight();
        var left = parseFloat(tooltip.css("left")) || 0;
        var top = parseFloat(tooltip.css("top")) || 0;
        var maxLeft = scrollX + viewportWidth - width - margin;
        var maxTop = scrollY + viewportHeight - height - margin;
        left = Math.max(scrollX + margin, Math.min(left, maxLeft));
        top = Math.max(scrollY + margin, Math.min(top, maxTop));
        tooltip.css({left: left + "px", top: top + "px"});
      };
      Tooltip.prototype._customClampInstalled = true;
    }
  }

  var TICK_STEPS_MS = [1, 5, 15, 30].map(function(s) { return s * 1000; })
    .concat([1, 5, 15, 30].map(function(m) { return m * 60000; }))
    .concat([1, 3, 6, 12].map(function(h) { return h * 3600000; }))
    .concat([1, 2, 7].map(function(d) { return d * 86400000; }));
  var DAY_MS = 86400000;

  function applyLocalTimeTicks(context) {
    var location = context.location;
    if (!location || location === "UTC" || !context.xAxis_ || !context.xScale || !window.moment || !moment.tz) {
      return;
    }
    var domain = context.xScale.domain();
    var start = +domain[0];
    var end = +domain[1];
    var width = context.visSize ? context.visSize[historian.constants.WIDTH] : 0;
    if (!(end > start) || !(width > 0)) {
      return;
    }
    var maxTicks = Math.max(2, Math.floor(width / 110));
    var step = TICK_STEPS_MS[TICK_STEPS_MS.length - 1];
    for (var index = 0; index < TICK_STEPS_MS.length; index++) {
      if ((end - start) / TICK_STEPS_MS[index] <= maxTicks) {
        step = TICK_STEPS_MS[index];
        break;
      }
    }
    var offsetMs = moment.tz(start, location).utcOffset() * 60000;
    var first = Math.ceil((start + offsetMs) / step) * step - offsetMs;
    var ticks = [];
    for (var time = first; time <= end && ticks.length < 500; time += step) {
      ticks.push(new Date(time));
    }
    context.xAxis_.tickValues(ticks).tickFormat(function(date) {
      var local = moment.tz(date, location);
      var midnight = local.hours() === 0 && local.minutes() === 0 && local.seconds() === 0;
      if (step >= DAY_MS || midnight) {
        return local.format("MM-DD");
      }
      if (step >= 60000) {
        return local.format("HH:mm");
      }
      return local.format("HH:mm:ss");
    });
  }

  function installUploadHook() {
    installHistorianLayoutFixes();
    if (!window.historian || !historian.requests || historian.requests._customHistorianUploadHookInstalled) {
      return;
    }
    var originalComplete = historian.requests.uploadComplete;
    historian.requests.uploadComplete = function(xhr) {
      var requestContext = this;
      var json = xhr && xhr.responseJSON;
      var originalHtml = json && json.html;
      if (!json) {
        showUploadError(xhr);
        return;
      }

      if (uploadStatusTimer) {
        clearInterval(uploadStatusTimer);
        uploadStatusTimer = null;
      }

      var renderHistorian = function() {
        if (json && originalHtml) {
          json.html = wrapResultHtml(originalHtml);
        }
        try {
          originalComplete.call(requestContext, xhr);
        } catch (error) {
          console.warn("Battery Historian result rendering failed", error);
          showUploadError(xhr);
          return false;
        } finally {
          if (json && originalHtml) {
            json.html = originalHtml;
          }
        }
        bindUploadPage();
        return true;
      };

      var finishEnhancement = function() {
        installMetricDropdownGuard();
        renderSubsystemStatePanel();
        addSignalPanel();
        showEnhancementStatus("Power AI extended signals are ready.", false);
      };
      var failEnhancement = function(error) {
        console.warn("Custom Historian timeline metrics were not added", error);
        installTimelineMetricConfigs();
        showEnhancementStatus("Battery Historian is ready, but Power AI extended signals could not be loaded.", true);
      };

      // The signal analysis starts together with the Historian upload (see the
      // form submit handler), so it is usually finished by now. Render once with
      // the extra metrics in that case. Rendering twice rebuilt the whole page a
      // few seconds after it appeared: the user's first zoom stuttered and was
      // reset to the initial range.
      var state = {done: false, error: null};
      var signalsReady = prepareHistorianResponse(xhr).then(function() {
        state.done = true;
      }, function(error) {
        state.done = true;
        state.error = error || new Error("signal analysis failed");
      });
      Promise.race([signalsReady, delay(SIGNAL_RENDER_GRACE_MS)]).then(function() {
        if (state.done) {
          if (!renderHistorian()) {
            return;
          }
          if (state.error) {
            failEnhancement(state.error);
          } else {
            finishEnhancement();
          }
          return;
        }
        if (!renderHistorian()) {
          return;
        }
        showEnhancementStatus("Battery Historian 已完成，Power AI 扩展信号正在后台解析…", false);
        signalsReady.then(function() {
          if (state.error) {
            failEnhancement(state.error);
            return;
          }
          // historian.initialize() replaces #body-contents, but initHistorianTabs only
          // builds a timeline when timeline.historian is unset. Drop the cached
          // HistorianV2 instances so the re-render targets the new #historian-v2 DOM
          // instead of the detached old container (which left the chart blank).
          var view = captureTimelineView();
          (historian.singleView_ || []).forEach(function(timeline) {
            timeline.historian = null;
          });
          if (!renderHistorian()) {
            return;
          }
          restoreTimelineView(view);
          finishEnhancement();
        });
      });
    };
    historian.requests._customHistorianUploadHookInstalled = true;
  }

  var SIGNAL_RENDER_GRACE_MS = 1500;

  // Save and restore the visible time range and scroll position across a re-render.
  function captureTimelineView() {
    var shell = document.querySelector("#analysis-shell");
    var view = {scrollTop: shell ? shell.scrollTop : 0, ranges: []};
    (historian.singleView_ || []).forEach(function(timeline, index) {
      var context = timeline.historian && timeline.historian.context_;
      if (!context || !context.xScale || !context.visSize) {
        return;
      }
      var width = context.visSize[historian.constants.WIDTH];
      var transform = context.zoomTransform_;
      if (!transform || transform.k === 1 && transform.x === 0) {
        return;
      }
      view.ranges[index] = [context.xScale.invert(0).getTime(), context.xScale.invert(width).getTime()];
    });
    return view;
  }

  function restoreTimelineView(view) {
    if (!view) {
      return;
    }
    (historian.singleView_ || []).forEach(function(timeline, index) {
      var range = view.ranges[index];
      var context = timeline.historian && timeline.historian.context_;
      if (!range || !context || !context.zoom || !context.xScaleUntransformed_) {
        return;
      }
      var x0 = context.xScaleUntransformed_(new Date(range[0]));
      var x1 = context.xScaleUntransformed_(new Date(range[1]));
      if (!(x1 > x0)) {
        return;
      }
      var scale = context.visSize[historian.constants.WIDTH] / (x1 - x0);
      context.zoom.transform(context.svgChart, d3.zoomIdentity.translate(-x0 * scale, 0).scale(scale));
    });
    var shell = document.querySelector("#analysis-shell");
    if (shell) {
      shell.scrollTop = view.scrollTop;
    }
  }

  function bindUploadPage() {
    ensureFeedbackModeEntry();
    var shell = document.querySelector("#analysis-shell");
    $("body").toggleClass("upload-page", !!shell);
    var appShell = document.querySelector("#analysis-app-shell");
    var sidebarToggle = document.querySelector("#analysis-sidebar-toggle");
    if (appShell && sidebarToggle) {
      var collapsed = false;
      try {
        collapsed = window.localStorage.getItem("powerai-sidebar-collapsed") === "1";
      } catch (error) {
        collapsed = false;
      }
      appShell.classList.toggle("sidebar-collapsed", collapsed);
      sidebarToggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
      sidebarToggle.setAttribute("aria-label", collapsed ? "展开侧边栏" : "收起侧边栏");
      sidebarToggle.setAttribute("title", collapsed ? "展开侧边栏" : "收起侧边栏");
      $(sidebarToggle).find(".glyphicon")
        .toggleClass("glyphicon-chevron-left", !collapsed)
        .toggleClass("glyphicon-chevron-right", collapsed);
      $(sidebarToggle).off("click.customHistorian").on("click.customHistorian", function() {
        var nextCollapsed = appShell.classList.toggle("sidebar-collapsed");
        sidebarToggle.setAttribute("aria-expanded", nextCollapsed ? "false" : "true");
        sidebarToggle.setAttribute("aria-label", nextCollapsed ? "展开侧边栏" : "收起侧边栏");
        sidebarToggle.setAttribute("title", nextCollapsed ? "展开侧边栏" : "收起侧边栏");
        $(sidebarToggle).find(".glyphicon")
          .toggleClass("glyphicon-chevron-left", !nextCollapsed)
          .toggleClass("glyphicon-chevron-right", nextCollapsed);
        try {
          window.localStorage.setItem("powerai-sidebar-collapsed", nextCollapsed ? "1" : "0");
        } catch (error) {
        }
      });
    }
    $("#bugreport").off("change.customHistorian").on("change.customHistorian", function(event) {
      files.bugreport = event.target.files[0] || null;
      signalAnalysisPromise = null;
    });
    $("#bugreport2").off("change.customHistorian").on("change.customHistorian", function(event) {
      files.bugreport2 = event.target.files[0] || null;
      signalAnalysisPromise = null;
    });
    $("form.form-signin").off("submit.customHistorian").on("submit.customHistorian", function() {
      startUploadStatusTimer();
      // Run the Power AI signal analysis in parallel with the Historian upload.
      signalAnalysisPromise = startSignalAnalysis();
      signalAnalysisPromise.catch(function() {});
    });
    $(".analysis-mode").off("click.customHistorian").on("click.customHistorian", function() {
      var mode = $(this).data("mode");
       var problem = mode === "problem";
       var feedback = mode === "feedback";
       var frame = feedback ? document.querySelector("#feedback-analysis-frame") :
         (problem ? document.querySelector("#problem-analysis-frame") : null);
      $(".analysis-mode").removeClass("active").attr("aria-selected", "false");
      $(this).addClass("active").attr("aria-selected", "true");
       $("#historian-upload-content, #historian-result-content").toggle(!problem && !feedback);
      $("#problem-analysis-content").toggle(problem);
       $("#feedback-analysis-content").toggle(feedback);
       $("#analysis-shell").toggleClass("problem-analysis-open", problem || feedback);
       $("body").toggleClass("problem-analysis-mode", problem || feedback);
       if ((problem || feedback) && frame && !frame.getAttribute("src")) {
        frame.src = frame.getAttribute("data-src");
      }
    });
  }

  installUploadHook();

  $(function() {
    installUploadHook();
    bindUploadPage();
    var observer = new MutationObserver(function() {
      $("body").toggleClass("upload-page", !!document.querySelector("#analysis-shell"));
      var subsystemContent = document.querySelector("#subsystem-state-content");
      if (timelineSignals.length && subsystemContent &&
          subsystemContent.textContent.indexOf("Upload a bugreport to view subsystem sleep snapshots.") >= 0) {
        renderSubsystemStatePanel();
      }
    });
    observer.observe(document.getElementById("body-contents") || document.body, {childList: true, subtree: true});
  });
})();

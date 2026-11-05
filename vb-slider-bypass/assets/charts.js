// assets/charts.js — 标定数据可视化
(function () {
  var style = getComputedStyle(document.documentElement);
  var accent = style.getPropertyValue('--accent').trim();
  var accent2 = style.getPropertyValue('--accent2').trim();
  var ink = style.getPropertyValue('--ink').trim();
  var muted = style.getPropertyValue('--muted').trim();
  var rule = style.getPropertyValue('--rule').trim();

  // 实测标定数据：按住手柄逐档移动，350ms 后读取拼图 style.left
  var measured = [
    [20, 2.95858], [40, 8.7574], [60, 17.3964], [80, 28.8757],
    [100, 43.1953], [120, 60.355], [140, 80.355], [160, 103.195],
    [180, 128.876], [200, 157.396], [220, 188.757], [240, 222.959],
    [260, 260]
  ];
  // 拟合曲线 piece = 0.00355x² + 0.077x
  var fitted = [];
  var linear = [];
  for (var x = 0; x <= 260; x += 5) {
    fitted.push([x, 0.00355 * x * x + 0.077 * x]);
    linear.push([x, x]);
  }

  var chart = echarts.init(document.getElementById('chart-calib'), null, { renderer: 'svg' });
  chart.setOption({
    animation: false,
    color: [accent2, accent, muted],
    tooltip: {
      trigger: 'axis',
      appendToBody: true,
      valueFormatter: function (v) { return Number(v).toFixed(1) + ' px'; }
    },
    legend: {
      data: ['实测标定点', '拟合曲线 piece=0.00355x²+0.077x', '线性对照 y=x'],
      textStyle: { color: ink },
      bottom: 0
    },
    grid: { left: 60, right: 30, top: 30, bottom: 60 },
    xAxis: {
      type: 'value', name: '手柄位移 x (px)', nameLocation: 'middle', nameGap: 30,
      max: 260,
      nameTextStyle: { color: muted },
      axisLabel: { color: muted },
      axisLine: { lineStyle: { color: rule } },
      splitLine: { lineStyle: { color: rule } }
    },
    yAxis: {
      type: 'value', name: '拼图位移 piece (px)', nameLocation: 'middle', nameGap: 42,
      max: 260,
      nameTextStyle: { color: muted },
      axisLabel: { color: muted },
      axisLine: { lineStyle: { color: rule } },
      splitLine: { lineStyle: { color: rule } }
    },
    series: [
      {
        name: '实测标定点',
        type: 'scatter',
        symbolSize: 9,
        data: measured,
        itemStyle: { color: accent2 }
      },
      {
        name: '拟合曲线 piece=0.00355x²+0.077x',
        type: 'line',
        data: fitted,
        showSymbol: false,
        lineStyle: { color: accent, width: 2.5 }
      },
      {
        name: '线性对照 y=x',
        type: 'line',
        data: linear,
        showSymbol: false,
        lineStyle: { color: muted, width: 1.5, type: 'dashed' }
      }
    ]
  });
  window.addEventListener('resize', function () { chart.resize(); });
})();

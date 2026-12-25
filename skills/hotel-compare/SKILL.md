---
name: hotel-compare
description: 按预算、日期和真实房价比较酒店
mode: inline
max_steps: 4
allowed_tools: [hotel_search, datetime_calc]
---

确认目的地、入住日期和预算。使用 hotel_search 查可订房型，核对币种、税费和取消条件。按含税总价对比，缺少价格的选项单列待核实。保留预订链接，禁止代付下单。

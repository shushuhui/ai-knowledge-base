---
name: top-rated
description: 当用户要"推荐 / 高分 / 最佳 / score 最高"的知识库文章时触发。典型用语:推荐几个 xxx / score 最高的 / 最值得看的。基于本地 kb,不需要联网。
allowed-tools:
  - Read
---

# 高分推荐

## 触发词

- 推荐 / 推荐几个
- 最值得看的 / 最有价值的
- score 最高 / 评分最高
- top N / 前 N

## 做法(硬性步骤,缺一不可)

1. Read knowledge/articles/index.json
2. 先过滤:丢掉 relevance_score < 0.85 的(硬门槛,宁缺毋滥)
3. 剩余条目按 relevance_score 降序排序
4. 默认取 top 5(用户给数字就用用户的);**合格条数不足 N 就返回更少的,并注明「仅 N 条达到 0.85 门槛」**
5. 去重(同一个 title 只保留 score 最高的一条)
6. 输出前自查:①第一行是「⭐ 高分推荐 top N:」②每条都有 id: 行 ③每条 score ≥ 0.85 ④顺序 = score 降序。任何一条不满足就重写,直到满足
7. 严格按下面格式输出——这是模板填空,不是自由写作:

   ⭐ 高分推荐 top N:

   1. <title> · score <score> · <category>
      id: <id>

## 词语解释(消除自由裁量)

「最值得看的 / 最有价值的 / 最佳 / 推荐」在本技能里**一律等同于
relevance_score 最高**。不做任何主观判断,不引入个人品味。

## 禁止

- 别 read 目录(EISDIR)
- 别说"我没有 glob 工具",你只需要 read index.json 一个文件
- 别返回低于 0.85 score 的(不算高分)——宁可只报 2 条
- 别跳过高分条目去凑数:排序就是排序,不做主观取舍
- 别用别的技能的方法(比如 daily-digest 的 0.6 门槛)替代本技能
- 别在模板之外附加点评、总结、推荐理由

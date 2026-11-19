#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""页首副标题（main_subtitle）回归用例。

背景：T4 验收时四个验收专员同时报「页首主标题与节标题指向不同主题」——
主标题写课程编号（LA.2.1.1 线性空间）、节标题写教材小节名（§ 3.1.1 子空间与基）。
配置层原先只有 main_title 一个字段，无法表达「课程编号 + 本节对应关系」的双口径，
学生首页看到两个互不解释的模块名。本用例锁定三条不变量：

T01  配了 main_subtitle → config.tex 生成 \\pdMainSubtitle 宏且值被写入；
T02  没配 main_subtitle → 仍生成 \\pdMainSubtitle 宏（空值），保证 main.tex 判空不断链；
T03  templates/main.tex 保留原主标题行原文（其它测试与产物契约依赖该行），
     并带副标题判空渲染语句；
T04  templates/config.tex 提供 \\pdMainSubtitle 的缺省定义（未经 gen_config 也不炸）。
"""
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import gen_config  # noqa: E402

TITLE_LINE = "  {\\Huge \\textbf{\\pdMainTitle}}"


def _make_project(tmp, cfg_text):
    with open(os.path.join(tmp, "config.yaml"), "w", encoding="utf-8") as f:
        f.write(cfg_text)
    # gen_config 需要模板目录下的 config-class.tex 作为基线
    for name in ("config-class.tex",):
        src = os.path.join(ROOT, "templates", name)
        if os.path.exists(src):
            shutil.copy(src, os.path.join(tmp, name))
    return tmp


BASE_CFG = """columns: 2
main_title: 'LA.2.1.1 线性空间'
output_format: pdf
delivery_profile: self_study
"""


class MainSubtitleTest(unittest.TestCase):
    def test_t01_subtitle_macro_written(self):
        tmp = tempfile.mkdtemp(prefix="qchain-subtitle-")
        try:
            _make_project(tmp, BASE_CFG + "main_subtitle: '对应教材 § 3.1.1 子空间与基'\n")
            rc = gen_config.generate(tmp)
            self.assertEqual(rc, 0)
            with open(os.path.join(tmp, "config.tex"), encoding="utf-8") as f:
                tex = f.read()
            self.assertIn("\\providecommand{\\pdMainSubtitle}{", tex)
            self.assertIn("对应教材 § 3.1.1 子空间与基", tex)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_t02_missing_key_yields_empty_macro(self):
        tmp = tempfile.mkdtemp(prefix="qchain-subtitle-")
        try:
            _make_project(tmp, BASE_CFG)
            rc = gen_config.generate(tmp)
            self.assertEqual(rc, 0)
            with open(os.path.join(tmp, "config.tex"), encoding="utf-8") as f:
                tex = f.read()
            # 缺键也要落宏：main.tex 里 \detokenize 判空依赖它存在
            self.assertIn("\\providecommand{\\pdMainSubtitle}{}", tex)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_t03_main_template_keeps_title_and_renders_subtitle(self):
        with open(os.path.join(ROOT, "templates", "main.tex"), encoding="utf-8") as f:
            tex = f.read()
        self.assertIn(TITLE_LINE, tex)  # 其它用例/产物契约依赖该行原文
        self.assertIn("\\pdMainSubtitle", tex)


    def test_t04_config_template_provides_default(self):
        with open(os.path.join(ROOT, "templates", "config.tex"), encoding="utf-8") as f:
            tex = f.read()
        self.assertIn("\\providecommand{\\pdMainSubtitle}{}", tex)

    def test_t05_field_registered(self):
        self.assertIn("main_subtitle", gen_config.FIELDS)
        self.assertEqual(gen_config.FIELDS["main_subtitle"][0], "text")


if __name__ == "__main__":
    unittest.main(verbosity=2)

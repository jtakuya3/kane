from kane.warrants import kind_of, parse_numbers, tokens, wanted


def test_wanted_and_kind():
    assert wanted("第12回新株予約権の月間行使状況に関するお知らせ")
    assert not wanted("ストック・オプション（新株予約権）の発行に関するお知らせ")
    assert not wanted("決算短信")
    assert kind_of("第70回新株予約権の行使完了及び月間行使状況") == "完了"
    assert kind_of("第三者割当による第24回新株予約権（行使価額修正条項付）の発行に関するお知らせ") == "発行"
    assert kind_of("第31回新株予約権の払込完了に関するお知らせ") == "発行"
    assert kind_of("第12回新株予約権の月間行使状況に関するお知らせ") == "月間"
    assert kind_of("第70回新株予約権の行使完了に関するお知らせ") == "完了"
    assert kind_of("新株予約権の大量行使に関するお知らせ") == "大量"


MONTHLY = ("2026年11月 交付株式数 1,430,000株 対象月間中に行使された新株予約権の数 発行総数 14,300個 発行総数 100,000個 "
           "前月末時点における未行使の新株予約権の数 41,100個 4,110,000株 月末時点における未行使の新株予約権の数 26,800個 2,680,000株 "
           "前月末時点における発行済株式数 20,195,000株")


def test_monthly():
    d = parse_numbers(tokens(MONTHLY), "月間")
    assert d["prev_unex"] == 41100 and d["unex"] == 26800 and d["total_units"] == 100000
    assert d["month_units"] == 14300 and d["delivered"] == 1430000 and d["issued_prev"] == 20195000
    assert d["spu"] == 100 and d["check"] == "ok"


def test_zero_month_ignores_wrong_columns():
    t = ("交付 対象月間中に行使 発行総数 187,000個 前月末 未行使 4,500個 月末 未行使 4,500個 "
         "交付 34,666,419株 前月末 発行済株式 116,129,569株")
    d = parse_numbers(tokens(t), "月間")
    assert d["month_units"] == 0 and d["delivered"] == 0 and d["total_units"] == 187000


def test_complete_sets_zero():
    t = "交付 16,056,000株 対象月間中に行使 発行総数 160,560個 発行総数 480,000個 前月末 未行使 160,560個 月末 未行使 発行総数"
    d = parse_numbers(tokens(t), "完了")
    assert d["unex"] == 0 and d["delivered"] == 16056000 and d["check"] == "ok"

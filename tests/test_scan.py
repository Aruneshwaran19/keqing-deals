import unittest
from scripts.scan import parse_deals, select_deals, inr


def row(app, discount, original, final, title="A &amp; B", url=None):
    return f'''
      <a href="{url or 'https://store.steampowered.com/app/'+app+'/Game/'}" class="search_result_row ds_collapse_flag">
        <img src="https://cdn.akamai.steamstatic.com/test.jpg">
        <span class="title">{title}</span>
        <div class="discount_pct">-{discount}%</div>
        <div class="discount_original_price">{original}</div>
        <div class="discount_final_price">{final}</div>
      </a>'''


class Tests(unittest.TestCase):
    def test_inr(self):
        self.assertEqual(inr("₹ 1,299.50"),129950)
        self.assertIsNone(inr("$19.99"))

    def test_parse(self):
        d, = parse_deals(row("123",80,"₹ 1,000","₹ 200"))
        self.assertEqual((d.title,d.discount,d.cents,d.key),("A & B",80,20000,"123:80:20000"))
        self.assertEqual(d.embed()["url"],"https://store.steampowered.com/app/123/")

    def test_foreign_and_invalid(self):
        self.assertEqual(parse_deals(row("123",80,"$10","$2")+row("456",90,"₹10","₹10")),[])
        self.assertEqual(parse_deals(row("123",80,"₹100","₹20",url="https://store.steampowered.com/sub/123/")),[])

    def test_free(self):
        d, = parse_deals(row("123",100,"₹500","Free"))
        self.assertEqual(d.cents,0)
        self.assertEqual(d.final,"₹0")

    def test_threshold_and_dedupe(self):
        deals=parse_deals(row("1",80,"₹100","₹20")+row("2",90,"₹100","₹10")+row("3",50,"₹100","₹50"))
        self.assertEqual([d.app for d in select_deals(deals,80,set(),1)],["2"])
        self.assertEqual([d.app for d in select_deals(deals,80,{deals[1].key},10)],["1"])
        self.assertEqual([d.app for d in select_deals(deals,50,set(),10)],["2","1","3"])


if __name__ == "__main__":
    unittest.main()

import unittest

from promo_monitor.config import Produto
from promo_monitor.regras import analisar, normalizar, termo_regex

S25 = Produto(
    nome="Galaxy S25 (base)",
    incluir=("s25",),
    excluir=("plus", "s25+", "ultra", "s25u", "edge", "fe"),
    preco_max=3500,
    preco_max_parcelado=3500,
    preco_min=1500,
)
GLOBAIS = ("capa", "capinha", "pelicula", "película", "case", "carregador", "suporte", "cabo")


def oc(texto, riscados=None):
    r = analisar(texto, [S25], GLOBAIS, riscados)
    return r[0] if r else None


class TestNormalizacao(unittest.TestCase):
    def test_normalizar(self):
        self.assertEqual(normalizar("Galaxy S25+ Ótimo"), "galaxy s25 plus otimo")
        self.assertEqual(normalizar("S25U"), "s25 ultra")
        self.assertEqual(normalizar("S25FE"), "s25 fe")
        self.assertEqual(normalizar("𝗚𝗮𝗹𝗮𝘅𝘆 𝗦𝟮𝟱"), "galaxy s25")
        self.assertEqual(normalizar("ɢᴀʟᴀxʏ ꜱ25 ᴘʟᴀᴄᴀ-ᴍãᴇ"), "galaxy s25 placa-mae")
        self.assertNotIn("amzn", normalizar("link https://amzn.to/3Xy25 aqui"))

    def test_termo(self):
        rx = termo_regex("s25")
        for t in ("galaxy s25 256gb", "galaxy s 25", "s-25", "(s25)"):
            self.assertTrue(rx.search(normalizar(t)), t)
        for t in ("s250", "gs25", "s2", "a25"):
            self.assertFalse(rx.search(normalizar(t)), t)


class TestProduto(unittest.TestCase):
    def test_variantes_excluidas(self):
        for t in (
            "Galaxy S25 Ultra 256GB R$ 5.499",
            "Samsung Galaxy S25+ 512GB por R$ 3.999",
            "Galaxy S25 Plus R$ 3.400",
            "Galaxy S25 FE 128GB R$ 2.599 no pix",
            "Galaxy S25 Edge R$ 3.299",
            "S25U por R$ 4.999",
            "Galaxy S25FE R$ 2.199",
        ):
            self.assertIsNone(oc(t), t)

    def test_acessorios(self):
        self.assertIsNone(oc("Capa Silicone Galaxy S25 R$ 49,90"))
        self.assertIsNone(oc("Película de vidro para S25 R$ 19,90"))
        # passou no texto mas fica fora da faixa de sanidade
        o = oc("Kit Galaxy S25 adaptador R$ 39,90")
        self.assertIsNotNone(o)
        self.assertFalse(o.dentro_do_limite)

    def test_brinde_nao_exclui(self):
        o = oc("Galaxy S25 256GB + capa de brinde\nR$ 3.299 no PIX")
        self.assertTrue(o.dentro_do_limite)
        self.assertEqual(o.preco_avista, 3299)

    def test_titulo_generico_com_variante(self):
        texto = (
            "🔥 PREÇO ABSURDO DE BOM NO S25!!\n"
            "➡️ Celular Samsung Galaxy S25 FE 5G 128GB 8GB Câmera Tripla Azul Marinho\n\n"
            "De: R$ 4.999\n✅ Por R$ 2.575 🔥 | 📣 Anúncio\n🎟️ Cupom: BLACK150"
        )
        self.assertIsNone(oc(texto))
        # título genérico sem variante continua valendo
        o = oc("CORRE, PRECINHO NO S25!\nPor R$ 3.199 no pix")
        self.assertEqual(o.preco_avista, 3199)

    def test_lista_com_varias_variantes(self):
        o = oc("🔥 Galaxy S25 - R$ 3.299\n🔥 Galaxy S25 Ultra - R$ 5.999\n🔥 Galaxy S25+ - R$ 4.199")
        self.assertEqual(o.preco_avista, 3299)
        self.assertTrue(o.dentro_do_limite)
        self.assertIn("mensagem cita outras variantes", o.duvidas)


class TestPrecos(unittest.TestCase):
    def test_pix_e_parcelado(self):
        o = oc(
            "📱 Samsung Galaxy S25 5G 256GB 12GB RAM\n"
            "💰 R$ 3.299,90 no PIX\n"
            "💳 ou 10x de R$ 349,90 sem juros\n"
            "🛒 https://amzn.to/abc123"
        )
        self.assertEqual(o.preco_avista, 3299.90)
        self.assertEqual((o.parcelas, o.valor_parcela, o.preco_parcelado_total), (10, 349.90, 3499.0))
        self.assertTrue(o.sem_juros)
        self.assertTrue(o.dentro_do_limite)
        self.assertTrue(o.certeza_alta)

    def test_de_por(self):
        o = oc("Galaxy S25 256GB\nDe R$ 4.999 por R$ 3.399 no pix")
        self.assertEqual(o.preco_avista, 3399)
        o = oc("Galaxy S25 256GB\nDe: R$ 4.999\nPor: R$ 3.399")
        self.assertEqual(o.preco_avista, 3399)

    def test_riscado_por_formatacao(self):
        o = oc("Galaxy S25 256GB\nR$ 4.999\nR$ 3.399 no pix", riscados=["R$ 4.999"])
        self.assertEqual(o.preco_avista, 3399)

    def test_total_parcelado(self):
        o = oc("Galaxy S25 128GB\nR$ 3.499 em até 10x sem juros")
        self.assertIsNone(o.preco_avista)
        self.assertEqual((o.preco_parcelado_total, o.parcelas), (3499, 10))
        self.assertTrue(o.dentro_do_limite)
        o = oc("Galaxy S25 por R$ 3.199 à vista ou R$ 3.599 em 12x")
        self.assertEqual(o.preco_avista, 3199)
        self.assertEqual(o.preco_parcelado_total, 3599)

    def test_total_parcelado_na_linha_seguinte(self):
        o = oc("Galaxy S25 256GB\nR$ 3.499\nem até 12x sem juros")
        self.assertEqual(o.preco_parcelado_total, 3499)
        self.assertTrue(o.sem_juros)

    def test_parcela_sem_de(self):
        o = oc("Galaxy S25\n12x R$ 299,90 sem juros")
        self.assertEqual((o.parcelas, o.valor_parcela), (12, 299.90))
        self.assertAlmostEqual(o.preco_parcelado_total, 3598.80)
        self.assertFalse(o.dentro_do_limite)
        o = oc("Galaxy S25\nR$ 289,90 12x sem juros")  # ambíguo: resolvido pela faixa
        self.assertEqual((o.parcelas, o.valor_parcela), (12, 289.90))
        self.assertIsNone(o.preco_avista)

    def test_parcela_nunca_vira_preco(self):
        o = oc("Galaxy S25 10x de R$ 329,90")
        self.assertIsNone(o.preco_avista)
        self.assertEqual(o.preco_parcelado_total, 3299)

    def test_ignora_desconto_e_specs(self):
        o = oc("Galaxy S25 256GB 12GB 4000mAh\nEconomize R$ 1.700!\nCupom de R$ 200\nPor R$ 3.299 no pix")
        self.assertEqual(o.preco_avista, 3299)

    def test_numero_solto(self):
        self.assertEqual(oc("Galaxy S25 256gb por 3299 no pix").preco_avista, 3299)
        self.assertEqual(oc("Galaxy S25 256gb 3.299").preco_avista, 3299)
        o = oc("Galaxy S25 chegou! 2025")
        self.assertIsNone(o.preco_avista)
        self.assertIn("sem preço identificado", o.duvidas)

    def test_acima_do_limite(self):
        o = oc("Galaxy S25 512GB R$ 4.299 no pix")
        self.assertEqual(o.preco_avista, 4299)
        self.assertFalse(o.dentro_do_limite)

    def test_a_partir_de(self):
        self.assertEqual(oc("Galaxy S25 a partir de R$ 3.199").preco_avista, 3199)

    def test_estatistica_de_preco_nao_e_oferta(self):
        o = oc("Smartphone Samsung Galaxy S25 256 GB\nR$ 3.748,50 em 12 parcelas no cartão de crédito\n"
               "Loja: Amazon\nMenor preço em 90 dias: R$ 3.580,71\nMediana dos preços de 90 dias: R$ 3.979,00")
        self.assertIsNone(o.preco_avista)
        self.assertEqual((o.parcelas, o.preco_parcelado_total), (12, 3748.50))

    def test_exigir(self):
        from promo_monitor.config import parse_produto

        p = parse_produto({"nome": "Slim 3", "incluir": ["slim 3"], "exigir": ["7735hs ou 8840hs", "16gb"],
                           "preco_max": 10000, "preco_min": 1500})
        self.assertEqual(p.exigir, (("7735hs", "8840hs"), ("16gb",)))
        ok = "Notebook Lenovo IdeaPad Slim 3 Ryzen 7-7735HS 16 GB 512GB\nR$ 3.499 no pix"
        self.assertEqual(len(analisar(ok, [p])), 1)
        self.assertEqual(len(analisar(ok.replace("7735HS", "8840HS"), [p])), 1)
        self.assertEqual(analisar(ok.replace("16 GB", "8GB"), [p]), [])          # falta 16gb
        self.assertEqual(analisar(ok.replace("7735HS", "5500U"), [p]), [])       # outro processador
        self.assertEqual(analisar("Acer Aspire Ryzen 7 7735HS 16GB R$ 3.000", [p]), [])  # não é Slim 3


if __name__ == "__main__":
    unittest.main()

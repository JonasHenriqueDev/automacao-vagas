// CV compatível com ATS: uma coluna, sem foto, tabelas, barras de nível nem seção "Sobre mim" (dicas do r/brdev).
// Os dados vêm de dados.json (strings inseridas como texto, nunca avaliadas como código).
#let d = json("dados.json")
// Layout: o render compacta (fonte, margens, espaços) quando o CV passa um pouco de uma página.
#let l = d.at("layout", default: (fonte: 10, mx: 1.9, my: 1.3, esp: 1.0))

// Metadados do PDF: alguns ATS leem título/palavras-chave do arquivo.
#set document(title: d.nome + " - " + d.titulo, author: d.nome, keywords: d.at("palavras_chave", default: ()))
#set page(paper: "a4", margin: (x: l.mx * 1cm, y: l.my * 1cm))
#set text(font: ("Liberation Sans", "Arial", "Helvetica", "DejaVu Sans", "Libertinus Serif"), size: l.fonte * 1pt, lang: d.idioma,
  // ATS: sem ligaduras ("fi", "fl" viram um glifo só e alguns parsers extraem lixo) e sem hifenização
  // (palavra-chave partida em duas linhas não casa com a busca).
  ligatures: false, discretionary-ligatures: false, historical-ligatures: false, hyphenate: false)
#set par(justify: false, leading: 0.55em * l.esp, spacing: 0.7em * l.esp)
#set list(indent: 0.4em, body-indent: 0.5em, spacing: 0.45em * l.esp)

// Hiperlinks clicáveis, mas com a aparência do texto ao redor (sem azul, sem sublinhado).
#show link: set text(fill: black)
#let contato(c) = if c.url != "" { link(c.url)[#c.texto] } else { [#c.texto] }

#let secao(titulo) = {
  v(0.7em * l.esp)
  text(size: (l.fonte + 1) * 1pt, weight: "bold")[#upper(titulo)]
  v(-0.5em)
  line(length: 100%, stroke: 0.6pt)
  v(0.1em)
}

#align(left)[
  #text(size: (l.fonte + 10) * 1pt, weight: "bold")[#d.nome] \
  #text(size: (l.fonte + 1) * 1pt)[#d.titulo] \
  #d.contato.filter(c => not c.url.starts-with("http")).map(contato).join([  |  ]) \
  #d.contato.filter(c => c.url.starts-with("http")).map(contato).join([  |  ])
]

#secao(d.rotulos.experiencia)
#for e in d.experiencias [
  #strong[#e.empresa] #h(1fr) #e.periodo \
  #emph[#e.cargo]#if e.local != "" [, #e.local]
  #list(..e.bullets.map(b => [#b.texto]))
  #if e.tecnologias.len() > 0 [
    #strong[#d.rotulos.tecnologias:] #e.tecnologias.join(", ")
  ]
  #v(0.2em * l.esp)
]

#secao(d.rotulos.skills)
#for g in d.skills [
  #strong[#g.categoria:] #g.itens.join(", ") \
]

#secao(d.rotulos.formacao)
#for f in d.formacao [
  #strong[#f.instituicao] #h(1fr) #f.periodo \
  #f.curso#if f.local != "" [, #f.local]
  #if f.detalhes != "" [ \ #f.detalhes]
  #v(0.2em * l.esp)
]

#if d.certificacoes.len() > 0 [
  #secao(d.rotulos.certificacoes)
  #list(..d.certificacoes.map(c => [#c]))
]

#secao(d.rotulos.idiomas)
#d.idiomas.join("  |  ")

// Total de páginas para o render (invisível no PDF).
#context [#metadata(counter(page).final().first()) <paginas>]

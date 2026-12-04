import http from 'node:http';

// 挂在画布 Basic 鉴权之后、JSON body parser 之前。仅允许固定的本机上游。
export function mountNovel(app) {
  app.use('/novel', (req, res) => {
    if (!process.env.CANVAS_PASS) return res.sendStatus(503);
    if (req.originalUrl.split('?')[0] === '/novel') return res.redirect(308, '/novel/');
    const upstream = http.request({hostname:'127.0.0.1',port:process.env.NOVEL_PORT,
      path:req.url,method:req.method,headers:{'content-type':req.headers['content-type'] || 'application/octet-stream',
      ...(req.headers['content-length'] ? {'content-length':req.headers['content-length']} : {})}}, response => {
      res.status(response.statusCode); for (const name of ['content-type','content-length','cache-control']) {
        if (response.headers[name]) res.setHeader(name,response.headers[name]);
      } response.pipe(res);
    });
    upstream.on('error',()=>{if (!res.headersSent) res.sendStatus(502);else res.destroy()});
    req.pipe(upstream);
  });
}

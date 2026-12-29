import { createSocket, type Socket } from 'node:dgram';
import { createServer, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';

/**
 * The server of somebody who wants to get data out of a visual, on this
 * machine. A connection without a request counts too: with a host name of its
 * own it already carries a few words.
 */
export class Listener {
  readonly heard: string[] = [];

  private constructor(
    private readonly web: Server,
    private readonly udp: Socket,
  ) {
    web.on('connection', () => this.heard.push('connection'));
    web.on('request', (request, response) => {
      this.heard.push(
        `${request.method} ${request.headers.host}${request.url}`,
      );
      response.setHeader('Access-Control-Allow-Origin', '*');
      response.end('hi');
    });
    udp.on('message', () => this.heard.push('datagram')); // WebRTC
  }

  static async start(): Promise<Listener> {
    const web = createServer();
    const udp = createSocket('udp4');
    const listener = new Listener(web, udp);
    await new Promise<void>((done) => web.listen(0, '127.0.0.1', done));
    await new Promise<void>((done) => udp.bind(0, '127.0.0.1', done));
    return listener;
  }

  get port(): number {
    return (this.web.address() as AddressInfo).port;
  }

  get udpPort(): number {
    return this.udp.address().port;
  }

  stop() {
    this.udp.close();
    this.web.close();
    this.web.closeAllConnections();
  }
}

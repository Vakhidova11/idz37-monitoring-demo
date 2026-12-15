var params = JSON.parse(value);
var request = new HttpRequest();
request.addHeader('Content-Type: application/json');
request.post('http://receiver:8080/alerts', JSON.stringify({
    status: params.event_value === '1' ? 'PROBLEM' : 'RESOLVED',
    event_id: params.event_id,
    subject: params.subject,
    body: params.message
}));
if (request.getStatus() !== 204) {
    throw 'Receiver returned HTTP ' + request.getStatus();
}
return JSON.stringify({accepted: true});

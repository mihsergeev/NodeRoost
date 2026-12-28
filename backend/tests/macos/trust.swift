// trust <root.pem> <leaf.pem> <name>: does the system accept this certificate for this name?
import Foundation
import Security

func cert(_ path: String) -> SecCertificate {
    let body = try! String(contentsOfFile: path, encoding: .utf8)
        .split(separator: "\n").filter { !$0.hasPrefix("-----") }.joined()
    return SecCertificateCreateWithData(nil, Data(base64Encoded: body)! as CFData)!
}
let arg = CommandLine.arguments
var trust: SecTrust?
SecTrustCreateWithCertificates(cert(arg[2]), SecPolicyCreateSSL(true, arg[3] as CFString), &trust)
SecTrustSetAnchorCertificates(trust!, [cert(arg[1])] as CFArray)
var error: CFError?
if SecTrustEvaluateWithError(trust!, &error) { print("trusted"); exit(0) }
let info = CFErrorCopyUserInfo(error!) as? [String: Any]
print("refused:", CFErrorCopyDescription(error!)!, (info?[NSUnderlyingErrorKey] as? NSError)?.localizedDescription ?? "")
exit(1)
